"""Dependency graph hydration and ``resolvelib``-backed constraint solver."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from resolvelib import AbstractProvider, BaseReporter, ResolutionImpossible, ResolutionTooDeep
from resolvelib import Resolver as ResolveLibResolver
from resolvelib.resolvers.criterion import Criterion

from mcpm.core.dedup import CrossPlatformDeduplicator
from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.exceptions import PackageNotFoundError, ResolutionError
from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    ModLoader,
    ReleaseChannel,
    SideRequirement,
    SourceType,
)
from mcpm.core.models.lockfile import LockedDependency, LockedPackage, Lockfile
from mcpm.core.models.manifest import ModEntry, ModManifest
from mcpm.core.models.package import PackageProject, PackageRelease
from mcpm.core.solver.versions import ModVersion, VersionRange
from mcpm.core.sources.registry import SourceRegistry
from mcpm.core.storage import compute_manifest_hash

_MAX_INCOMPATIBILITY_RETRIES = 16


@dataclass(frozen=True)
class ModRequirement:
    """A constraint on a canonical mod project identifier fed into ``resolvelib``."""

    identifier: str
    display_name: str
    version_range: str = "*"
    pinned_version_id: str | None = None
    channels: tuple[ReleaseChannel, ...] = (ReleaseChannel.RELEASE,)
    explicit: bool = False


@dataclass(frozen=True)
class ModCandidate:
    """A concrete candidate release considered by ``resolvelib``."""

    identifier: str
    project: PackageProject
    release: PackageRelease


@dataclass
class ResolutionResult:
    """Output of ``DependencyResolver.resolve()``."""

    lockfile: Lockfile
    warnings: list[str] = field(default_factory=list)


@dataclass
class _HydratedCatalog:
    """In-memory snapshot of projects and compatible releases fetched asynchronously."""

    projects: dict[str, PackageProject] = field(default_factory=dict)
    releases: dict[str, list[PackageRelease]] = field(default_factory=dict)
    root_names_by_id: dict[str, str] = field(default_factory=dict)


class _ModResolutionProvider(AbstractProvider[ModRequirement, ModCandidate, str]):
    """``resolvelib`` provider operating over an async-hydrated ``_HydratedCatalog``."""

    def __init__(
        self,
        catalog: _HydratedCatalog,
        *,
        game_version: str,
        loader: ModLoader,
        default_channels: tuple[ReleaseChannel, ...],
        blocked_candidates: set[tuple[str, str]] | None = None,
    ) -> None:
        self._catalog = catalog
        self._game_version = game_version
        self._loader = loader
        self._default_channels = default_channels
        self._blocked_candidates = blocked_candidates or set()
        self._range_cache: dict[str, VersionRange] = {}

    def _get_range(self, spec: str) -> VersionRange:
        cached = self._range_cache.get(spec)
        if cached is None:
            cached = VersionRange.parse(spec)
            self._range_cache[spec] = cached
        return cached

    def identify(self, requirement_or_candidate: ModRequirement | ModCandidate) -> str:
        return requirement_or_candidate.identifier

    def get_preference(
        self,
        identifier: str,
        resolutions: Mapping[str, ModCandidate],
        candidates: Mapping[str, Iterator[ModCandidate]],
        information: Mapping[str, Iterator[object]],
        backtrack_causes: Sequence[object],
    ) -> tuple[int, int, str]:
        is_explicit = 0 if identifier in self._catalog.root_names_by_id else 1
        candidate_count = len(self._catalog.releases.get(identifier, ()))
        return (is_explicit, candidate_count, identifier)

    def find_matches(
        self,
        identifier: str,
        requirements: Mapping[str, Iterator[ModRequirement]],
        incompatibilities: Mapping[str, Iterator[ModCandidate]],
    ) -> Iterable[ModCandidate]:
        project = self._catalog.projects.get(identifier)
        if project is None:
            return []

        reqs = list(requirements[identifier])
        bad_version_ids = {cand.release.ref.version_id for cand in incompatibilities[identifier]}

        matched: list[ModCandidate] = []
        for release in self._catalog.releases.get(identifier, ()):
            version_id = release.ref.version_id or ""
            if version_id in bad_version_ids:
                continue
            if (identifier, version_id) in self._blocked_candidates:
                continue
            candidate = ModCandidate(identifier=identifier, project=project, release=release)
            if all(self.is_satisfied_by(req, candidate) for req in reqs):
                matched.append(candidate)

        matched.sort(
            key=lambda cand: (
                ModVersion.parse(cand.release.version_number),
                cand.release.published_at.timestamp() if cand.release.published_at else 0.0,
            ),
            reverse=True,
        )
        return matched

    def is_satisfied_by(self, requirement: ModRequirement, candidate: ModCandidate) -> bool:
        if requirement.identifier != candidate.identifier:
            return False
        release = candidate.release
        if not release.supports(game_version=self._game_version, loader=self._loader):
            return False
        if requirement.pinned_version_id is not None:
            return release.ref.version_id == requirement.pinned_version_id
        if release.channel not in requirement.channels:
            return False
        return self._get_range(requirement.version_range).contains(release.version_number)

    def get_dependencies(self, candidate: ModCandidate) -> Iterable[ModRequirement]:
        embedded_ids = {emb.mod_id for emb in candidate.release.embedded_mods}
        deps: list[ModRequirement] = []
        for dep in candidate.release.dependencies:
            if dep.kind is not DependencyKind.REQUIRED:
                continue
            if dep.mod_id and dep.mod_id in embedded_ids:
                continue
            if dep.project_ref is None:
                # Phase 3 JAR-metadata dependencies (mod_id only) will be resolved via mod_id index.
                continue
            dep_id = dep.project_ref.canonical_key
            dep_project = self._catalog.projects.get(dep_id)
            display_name = dep_project.slug if dep_project else dep.project_ref.project_id
            deps.append(
                ModRequirement(
                    identifier=dep_id,
                    display_name=display_name,
                    version_range=dep.version_range or "*",
                    pinned_version_id=dep.project_ref.version_id,
                    channels=self._default_channels,
                    explicit=False,
                )
            )
        return deps


class DependencyResolver:
    """Resolves a ``ModManifest`` into a deterministic ``Lockfile`` via ``resolvelib``."""

    def __init__(
        self,
        registry: SourceRegistry,
        *,
        event_sink: EventSink | None = None,
        deduplicate: bool = True,
    ) -> None:
        self._registry = registry
        self._events: EventSink = event_sink or NullEventSink()
        self._deduplicate = deduplicate

    async def resolve(
        self,
        manifest: ModManifest,
        *,
        existing_lockfile: Lockfile | None = None,
        upgrade_mods: set[str] | None = None,
    ) -> ResolutionResult:
        """Resolve all active mods and transitive dependencies for ``manifest``.

        Args:
            manifest: Parsed ``modlist.toml``.
            existing_lockfile: Optional prior lockfile; when provided, non-upgraded
                pinned mods keep their locked versions if still compatible.
            upgrade_mods: Optional set of mod names to explicitly upgrade (``None``
                means fresh resolution of all mods).
        """
        active_mods = manifest.active_mods()
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.RESOLVE_STARTED,
                message=(
                    f"Resolving {len(active_mods)} mods for Minecraft "
                    f"{manifest.instance.minecraft_version} ({manifest.instance.loader.value})"
                ),
                total=len(active_mods),
            )
        )

        if not active_mods:
            empty_lock = Lockfile(
                manifest_hash=compute_manifest_hash(manifest),
                minecraft_version=manifest.instance.minecraft_version,
                loader=manifest.instance.loader,
                loader_version=manifest.instance.loader_version,
                side=manifest.instance.side,
                packages=[],
            )
            await self._events.emit(
                ProgressEvent(
                    kind=EventKind.RESOLVE_FINISHED,
                    message="Resolved 0 packages",
                    current=0,
                    total=0,
                )
            )
            return ResolutionResult(lockfile=empty_lock)

        catalog, root_requirements, warnings = await self._hydrate_catalog(
            manifest,
            active_mods,
            existing_lockfile=existing_lockfile,
            upgrade_mods=upgrade_mods,
        )

        # Apply manifest overrides as additional root constraints when targeting known packages.
        for override_key, constraint in manifest.overrides.items():
            matched_id = _find_identifier_for_override(override_key, catalog)
            if matched_id is not None:
                root_requirements.append(
                    ModRequirement(
                        identifier=matched_id,
                        display_name=override_key,
                        version_range=constraint,
                        channels=tuple(manifest.sources.allow_channels),
                        explicit=False,
                    )
                )

        default_channels = tuple(manifest.sources.allow_channels) or (ReleaseChannel.RELEASE,)
        mapping = self._run_solver(
            catalog,
            root_requirements,
            game_version=manifest.instance.minecraft_version,
            loader=manifest.instance.loader,
            default_channels=default_channels,
        )

        lockfile = _build_lockfile(
            manifest=manifest,
            catalog=catalog,
            mapping=mapping,
        )

        if self._deduplicate:
            deduper = CrossPlatformDeduplicator(self._registry)
            lockfile, dedup_warnings = await deduper.enrich_and_deduplicate(
                lockfile,
                source_priority=manifest.sources.order,
            )
            warnings.extend(dedup_warnings)

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.RESOLVE_FINISHED,
                message=f"Resolved {len(lockfile.packages)} packages",
                current=len(lockfile.packages),
                total=len(lockfile.packages),
            )
        )
        return ResolutionResult(lockfile=lockfile, warnings=warnings)

    async def _hydrate_catalog(
        self,
        manifest: ModManifest,
        active_mods: dict[str, ModEntry],
        *,
        existing_lockfile: Lockfile | None,
        upgrade_mods: set[str] | None,
    ) -> tuple[_HydratedCatalog, list[ModRequirement], list[str]]:
        catalog = _HydratedCatalog()
        warnings: list[str] = []
        root_requirements: list[ModRequirement] = []
        default_channels = tuple(manifest.sources.allow_channels) or (ReleaseChannel.RELEASE,)
        locked_by_name = existing_lockfile.by_name() if existing_lockfile else {}

        # Wave 0: resolve all explicit root projects concurrently.
        async def _resolve_root(
            mod_name: str, entry: ModEntry
        ) -> tuple[str, ModEntry, PackageProject]:
            identifier = entry.target_identifier(mod_name)
            project = await self._registry.resolve_project_with_fallback(
                identifier,
                preferred=entry.source,
                priority=manifest.sources.order,
            )
            await self._events.emit(
                ProgressEvent(
                    kind=EventKind.RESOLVE_PACKAGE,
                    message=f"Fetched metadata for {project.name}",
                    package=mod_name,
                )
            )
            return mod_name, entry, project

        try:
            resolved_roots = await asyncio.gather(
                *(_resolve_root(name, entry) for name, entry in active_mods.items())
            )
        except PackageNotFoundError as exc:
            raise ResolutionError(f"Could not find declared mod: {exc}") from exc

        frontier: list[PackageProject] = []
        for mod_name, entry, project in resolved_roots:
            canonical_id = project.ref.canonical_key
            catalog.projects[canonical_id] = project
            catalog.root_names_by_id[canonical_id] = mod_name
            frontier.append(project)

            channels = (entry.channel,) if entry.channel is not None else default_channels
            pinned_version_id: str | None = None
            if (
                existing_lockfile is not None
                and mod_name in locked_by_name
                and (entry.pinned or (upgrade_mods is not None and mod_name not in upgrade_mods))
            ):
                locked_pkg = locked_by_name[mod_name]
                if locked_pkg.ref.canonical_key == canonical_id:
                    pinned_version_id = locked_pkg.version_id

            root_requirements.append(
                ModRequirement(
                    identifier=canonical_id,
                    display_name=mod_name,
                    version_range=entry.version,
                    pinned_version_id=pinned_version_id,
                    channels=channels,
                    explicit=True,
                )
            )

        # Iterative BFS waves: fetch releases and discover transitive REQUIRED dependencies.
        while frontier:
            wave_projects = [
                proj for proj in frontier if proj.ref.canonical_key not in catalog.releases
            ]
            if not wave_projects:
                break

            async def _fetch_releases(
                proj: PackageProject,
            ) -> tuple[str, list[PackageRelease]]:
                source = self._registry.get(proj.ref.source)
                releases = await source.get_releases(
                    proj.ref.project_id,
                    game_version=manifest.instance.minecraft_version,
                    loader=manifest.instance.loader,
                )
                return proj.ref.canonical_key, releases

            release_batches = await asyncio.gather(*(_fetch_releases(p) for p in wave_projects))

            discovered_by_source: dict[SourceType, set[str]] = {}
            for canonical_id, releases in release_batches:
                catalog.releases[canonical_id] = releases
                for release in releases:
                    for dep in release.dependencies:
                        if dep.kind is not DependencyKind.REQUIRED or dep.project_ref is None:
                            continue
                        dep_key = dep.project_ref.canonical_key
                        if dep_key not in catalog.projects:
                            discovered_by_source.setdefault(dep.project_ref.source, set()).add(
                                dep.project_ref.project_id
                            )

            next_frontier: list[PackageProject] = []
            for source_type, project_ids in discovered_by_source.items():
                source = self._registry.get(source_type)
                fetched = await source.get_projects_batch(sorted(project_ids))
                for pid in sorted(project_ids):
                    proj = fetched.get(pid)
                    if proj is None:
                        warnings.append(
                            f"Dependency {source_type.value}:{pid} could not be fetched from source"
                        )
                        continue
                    dep_key = proj.ref.canonical_key
                    if dep_key not in catalog.projects:
                        catalog.projects[dep_key] = proj
                        next_frontier.append(proj)
                        await self._events.emit(
                            ProgressEvent(
                                kind=EventKind.RESOLVE_PACKAGE,
                                message=f"Discovered dependency {proj.name}",
                                package=proj.slug,
                            )
                        )
            frontier = next_frontier

        return catalog, root_requirements, warnings

    def _run_solver(
        self,
        catalog: _HydratedCatalog,
        root_requirements: list[ModRequirement],
        *,
        game_version: str,
        loader: ModLoader,
        default_channels: tuple[ReleaseChannel, ...],
    ) -> dict[str, ModCandidate]:
        blocked: set[tuple[str, str]] = set()
        last_conflict: str | None = None

        for _ in range(_MAX_INCOMPATIBILITY_RETRIES):
            provider = _ModResolutionProvider(
                catalog,
                game_version=game_version,
                loader=loader,
                default_channels=default_channels,
                blocked_candidates=blocked,
            )
            resolver: ResolveLibResolver[ModRequirement, ModCandidate, str] = ResolveLibResolver(
                provider, BaseReporter()
            )
            try:
                result = resolver.resolve(root_requirements)
            except ResolutionImpossible as exc:
                conflicts = _format_causes(exc.causes, catalog)
                if last_conflict:
                    conflicts.append(last_conflict)
                raise ResolutionError(
                    "Could not resolve compatible mod versions:\n  - " + "\n  - ".join(conflicts),
                    conflicts=conflicts,
                ) from exc
            except ResolutionTooDeep as exc:
                raise ResolutionError(
                    "Dependency resolution exceeded maximum backtracking depth"
                ) from exc

            mapping = dict(result.mapping)
            incompatibility = _find_incompatibility(mapping)
            if incompatibility is None:
                return mapping

            left_cand, right_cand = incompatibility
            last_conflict = (
                f"{left_cand.project.slug} ({left_cand.release.version_number}) is incompatible "
                f"with {right_cand.project.slug} ({right_cand.release.version_number})"
            )
            # Block the conflicting version of the declaring package so resolvelib can backtrack
            # to another version (if one exists without that incompatibility).
            blocked.add((left_cand.identifier, left_cand.release.ref.version_id or ""))

        raise ResolutionError(
            f"Could not resolve mod incompatibilities: {last_conflict or 'unknown conflict'}",
            conflicts=[last_conflict] if last_conflict else [],
        )


def _find_incompatibility(
    mapping: Mapping[str, ModCandidate],
) -> tuple[ModCandidate, ModCandidate] | None:
    """Detect if any selected candidate declares an ``INCOMPATIBLE`` edge to another."""
    for candidate in mapping.values():
        for dep in candidate.release.dependencies:
            if dep.kind is not DependencyKind.INCOMPATIBLE or dep.project_ref is None:
                continue
            other = mapping.get(dep.project_ref.canonical_key)
            if other is None:
                continue
            if (
                dep.project_ref.version_id is not None
                and other.release.ref.version_id != dep.project_ref.version_id
            ):
                continue
            return candidate, other
    return None


def _find_identifier_for_override(override_key: str, catalog: _HydratedCatalog) -> str | None:
    if override_key in catalog.projects:
        return override_key
    for canonical_id, root_name in catalog.root_names_by_id.items():
        if root_name == override_key:
            return canonical_id
    for canonical_id, project in catalog.projects.items():
        if project.slug == override_key or project.ref.project_id == override_key:
            return canonical_id
    return None


def _format_causes(
    causes: Iterable[object],
    catalog: _HydratedCatalog,
) -> list[str]:
    messages: list[str] = []
    for cause in causes:
        req = getattr(cause, "requirement", None)
        parent = getattr(cause, "parent", None)
        if isinstance(req, ModRequirement):
            project = catalog.projects.get(req.identifier)
            name = project.slug if project else req.display_name
            spec = req.pinned_version_id or req.version_range
            if isinstance(parent, ModCandidate):
                messages.append(
                    f"{parent.project.slug} {parent.release.version_number} requires "
                    f"{name} ({spec}), but no compatible release was found"
                )
            else:
                messages.append(
                    f"Manifest requires {name} ({spec}), but no compatible release was found"
                )
        else:
            messages.append(str(cause))
    return messages or ["Unsatisfiable dependency constraints"]


def _merge_environment(
    project_env: EnvironmentSupport, release_env: EnvironmentSupport
) -> EnvironmentSupport:
    return EnvironmentSupport(
        client=(
            release_env.client
            if release_env.client is not SideRequirement.UNKNOWN
            else project_env.client
        ),
        server=(
            release_env.server
            if release_env.server is not SideRequirement.UNKNOWN
            else project_env.server
        ),
    )


def _build_lockfile(
    *,
    manifest: ModManifest,
    catalog: _HydratedCatalog,
    mapping: Mapping[str, ModCandidate],
) -> Lockfile:
    # Assign deterministic unique canonical names (manifest key for roots, slug for deps).
    name_by_id: dict[str, str] = {}
    used_names: set[str] = set()

    for canonical_id, root_name in catalog.root_names_by_id.items():
        if canonical_id in mapping:
            name_by_id[canonical_id] = root_name
            used_names.add(root_name)

    priority_order = manifest.sources.order

    def _source_rank(source: SourceType) -> int:
        try:
            return priority_order.index(source)
        except ValueError:
            return len(priority_order)

    for canonical_id, candidate in sorted(
        mapping.items(),
        key=lambda item: (_source_rank(item[1].project.ref.source), item[0]),
    ):
        if canonical_id in name_by_id:
            continue
        base_name = candidate.project.slug
        assigned = base_name
        if assigned in used_names:
            assigned = f"{base_name}-{candidate.project.ref.project_id}"
        name_by_id[canonical_id] = assigned
        used_names.add(assigned)

    locked_packages: list[LockedPackage] = []
    for canonical_id, candidate in mapping.items():
        release = candidate.release
        primary_file = release.primary_file
        if primary_file is None:
            raise ResolutionError(
                f"Selected release {candidate.project.slug} {release.version_number} "
                f"has no downloadable files"
            )

        locked_deps: list[LockedDependency] = []
        seen_deps: set[tuple[str, DependencyKind]] = set()
        for dep in release.dependencies:
            if dep.project_ref is None:
                continue
            dep_name = name_by_id.get(dep.project_ref.canonical_key)
            if dep_name is None:
                continue
            dep_key = (dep_name, dep.kind)
            if dep_key not in seen_deps:
                seen_deps.add(dep_key)
                locked_deps.append(LockedDependency(name=dep_name, kind=dep.kind))

        locked_packages.append(
            LockedPackage(
                name=name_by_id[canonical_id],
                mod_ids=list(release.mod_ids),
                provides=list(release.provides),
                source=release.ref.source,
                project_id=release.ref.project_id,
                version_id=release.ref.version_id or "",
                version=release.version_number,
                filename=primary_file.filename,
                url=primary_file.url,
                size=primary_file.size,
                hashes=primary_file.hashes,
                environment=_merge_environment(candidate.project.environment, release.environment),
                explicit=canonical_id in catalog.root_names_by_id,
                dependencies=locked_deps,
                embedded_mods=list(release.embedded_mods),
            )
        )

    lockfile = Lockfile(
        manifest_hash=compute_manifest_hash(manifest),
        minecraft_version=manifest.instance.minecraft_version,
        loader=manifest.instance.loader,
        loader_version=manifest.instance.loader_version,
        side=manifest.instance.side,
        packages=locked_packages,
    )
    return lockfile.canonicalized()


# Re-export Criterion only for typing clarity if needed externally
__all__ = [
    "Criterion",
    "DependencyResolver",
    "ModCandidate",
    "ModRequirement",
    "ResolutionResult",
]
