"""Dependency graph hydration, JAR inspection enrichment, and ``resolvelib`` solver."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from resolvelib import AbstractProvider, BaseReporter, ResolutionImpossible, ResolutionTooDeep
from resolvelib import Resolver as ResolveLibResolver
from resolvelib.resolvers.criterion import Criterion

from mcpm.core.dedup import CrossPlatformDeduplicator
from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.exceptions import (
    InspectionError,
    LoaderError,
    PackageNotFoundError,
    ResolutionError,
    SourceError,
)
from mcpm.core.inspector import JarInspector, JarMetadata
from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    ModLoader,
    ReleaseChannel,
    SideRequirement,
    SourceType,
)
from mcpm.core.models.lockfile import LockedDependency, LockedLoader, LockedPackage, Lockfile
from mcpm.core.models.manifest import ModEntry, ModManifest
from mcpm.core.models.package import PackageProject, PackageRelease, SearchQuery
from mcpm.core.solver.versions import ModVersion, VersionRange
from mcpm.core.sources.registry import SourceRegistry
from mcpm.core.storage import compute_manifest_hash

if TYPE_CHECKING:
    from mcpm.core.loaders.base import LoaderRegistry

InspectMode = Literal["auto", "always", "never"]

_MAX_INCOMPATIBILITY_RETRIES = 16
_MAX_INSPECT_RELEASES_PER_PROJECT = 3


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
    """In-memory snapshot of projects, releases, JAR metadata, and mod_id indexes."""

    projects: dict[str, PackageProject] = field(default_factory=dict)
    releases: dict[str, list[PackageRelease]] = field(default_factory=dict)
    root_names_by_id: dict[str, str] = field(default_factory=dict)
    jar_metadata: dict[str, JarMetadata] = field(default_factory=dict)
    mod_id_index: dict[str, str] = field(default_factory=dict)

    def register_project_aliases(
        self,
        canonical_id: str,
        project: PackageProject,
        releases: Sequence[PackageRelease] = (),
    ) -> None:
        self.mod_id_index.setdefault(project.slug.lower(), canonical_id)
        normalized_slug = project.slug.lower().replace("-", "_")
        self.mod_id_index.setdefault(normalized_slug, canonical_id)
        for release in releases:
            for mid in (*release.mod_ids, *release.provides):
                key = mid.lower()
                self.mod_id_index.setdefault(key, canonical_id)
                self.mod_id_index.setdefault(key.replace("-", "_"), canonical_id)
                self.mod_id_index.setdefault(key.replace("_", "-"), canonical_id)

    def lookup_mod_id(self, mod_id: str) -> str | None:
        lower = mod_id.lower()
        return (
            self.mod_id_index.get(lower)
            or self.mod_id_index.get(lower.replace("_", "-"))
            or self.mod_id_index.get(lower.replace("-", "_"))
        )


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

        # Enforce actual Minecraft version constraint discovered inside the JAR manifest.
        jar_meta = self._catalog.jar_metadata.get(release.ref.release_key)
        if (
            jar_meta is not None
            and jar_meta.minecraft_constraint
            and not self._get_range(jar_meta.minecraft_constraint).contains(self._game_version)
        ):
            return False

        if requirement.pinned_version_id is not None:
            return release.ref.version_id == requirement.pinned_version_id
        if release.channel not in requirement.channels:
            return False
        return self._get_range(requirement.version_range).contains(release.version_number)

    def get_dependencies(self, candidate: ModCandidate) -> Iterable[ModRequirement]:
        self_satisfied = {mid.lower() for mid in candidate.release.satisfied_mod_ids()}
        deps: list[ModRequirement] = []
        seen_keys: set[tuple[str, str, str | None]] = set()

        for dep in candidate.release.dependencies:
            if dep.kind is not DependencyKind.REQUIRED:
                continue
            if dep.mod_id and dep.mod_id.lower() in self_satisfied:
                # Already satisfied by this release itself or an embedded Jar-in-Jar!
                continue

            dep_id: str | None = None
            pinned_version_id: str | None = None
            if dep.project_ref is not None:
                dep_id = dep.project_ref.canonical_key
                pinned_version_id = dep.project_ref.version_id
            elif dep.mod_id is not None:
                dep_id = self._catalog.lookup_mod_id(dep.mod_id)

            if dep_id is None or dep_id == candidate.identifier:
                continue

            version_range = dep.version_range or "*"
            dedup_key = (dep_id, version_range, pinned_version_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            dep_project = self._catalog.projects.get(dep_id)
            display_name = (
                dep_project.slug
                if dep_project
                else (dep.mod_id or (dep.project_ref.project_id if dep.project_ref else dep_id))
            )
            deps.append(
                ModRequirement(
                    identifier=dep_id,
                    display_name=display_name,
                    version_range=version_range,
                    pinned_version_id=pinned_version_id,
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
        inspector: JarInspector | None = None,
        inspect_mode: InspectMode = "auto",
        loader_registry: LoaderRegistry | None = None,
    ) -> None:
        self._registry = registry
        self._events: EventSink = event_sink or NullEventSink()
        self._deduplicate = deduplicate
        self._inspector = inspector
        self._inspect_mode: InspectMode = inspect_mode
        self._loader_registry = loader_registry

    async def resolve(
        self,
        manifest: ModManifest,
        *,
        existing_lockfile: Lockfile | None = None,
        upgrade_mods: set[str] | None = None,
    ) -> ResolutionResult:
        """Resolve all active mods and transitive dependencies for ``manifest``."""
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
            resolved_loader_ver, locked_loader = await self._resolve_loader_artifact(
                manifest, constraints=()
            )
            empty_lock = Lockfile(
                manifest_hash=compute_manifest_hash(manifest),
                minecraft_version=manifest.instance.minecraft_version,
                loader=manifest.instance.loader,
                loader_version=resolved_loader_ver or manifest.instance.loader_version,
                loader_artifact=locked_loader,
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

        loader_constraints = [
            meta.loader_constraint
            for cand in mapping.values()
            if (meta := catalog.jar_metadata.get(cand.release.ref.release_key)) is not None
            and meta.loader_constraint
        ]
        resolved_loader_ver, locked_loader = await self._resolve_loader_artifact(
            manifest, constraints=loader_constraints
        )

        lockfile = _build_lockfile(
            manifest=manifest,
            catalog=catalog,
            mapping=mapping,
            resolved_loader_version=resolved_loader_ver,
            locked_loader=locked_loader,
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

    async def _resolve_loader_artifact(
        self,
        manifest: ModManifest,
        *,
        constraints: Sequence[str],
    ) -> tuple[str | None, LockedLoader | None]:
        if self._loader_registry is None or not manifest.instance.manage_loader:
            return manifest.instance.loader_version, None

        try:
            provider = self._loader_registry.get(manifest.instance.loader)
            resolved = await provider.resolve_version(
                manifest.instance.minecraft_version,
                pinned=manifest.instance.loader_version,
                constraints=constraints,
            )
            artifact = await provider.get_artifact(
                manifest.instance.minecraft_version,
                resolved.version,
                side=manifest.instance.side,
            )
        except LoaderError as exc:
            raise ResolutionError(str(exc), conflicts=[str(exc)]) from exc

        return resolved.version, artifact.to_locked_loader()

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
        unresolved_mod_ids: set[str] = set()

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
            catalog.register_project_aliases(canonical_id, project)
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

        # Iterative BFS waves: fetch releases, optionally run fallback JAR inspection,
        # and discover transitive REQUIRED dependencies (by project_ref or runtime mod_id).
        while frontier:
            wave_projects = [
                proj for proj in frontier if proj.ref.canonical_key not in catalog.releases
            ]
            if not wave_projects:
                break

            async def _fetch_releases(
                proj: PackageProject,
            ) -> tuple[PackageProject, list[PackageRelease]]:
                source = self._registry.get(proj.ref.source)
                releases = await source.get_releases(
                    proj.ref.project_id,
                    game_version=manifest.instance.minecraft_version,
                    loader=manifest.instance.loader,
                )
                return proj, releases

            release_batches = await asyncio.gather(*(_fetch_releases(p) for p in wave_projects))

            discovered_by_source: dict[SourceType, set[str]] = {}
            discovered_mod_ids: set[str] = set()

            for proj, releases in release_batches:
                canonical_id = proj.ref.canonical_key
                enriched_releases, inspect_warnings = await self._maybe_inspect_releases(
                    proj, releases, catalog
                )
                warnings.extend(inspect_warnings)
                catalog.releases[canonical_id] = enriched_releases
                catalog.register_project_aliases(canonical_id, proj, enriched_releases)

                for release in enriched_releases:
                    self_satisfied = {mid.lower() for mid in release.satisfied_mod_ids()}
                    for dep in release.dependencies:
                        if dep.kind is not DependencyKind.REQUIRED:
                            continue
                        if dep.project_ref is not None:
                            dep_key = dep.project_ref.canonical_key
                            if dep_key not in catalog.projects:
                                discovered_by_source.setdefault(dep.project_ref.source, set()).add(
                                    dep.project_ref.project_id
                                )
                        elif dep.mod_id is not None:
                            dep_mid = dep.mod_id.lower()
                            if (
                                dep_mid not in self_satisfied
                                and catalog.lookup_mod_id(dep_mid) is None
                                and dep_mid not in unresolved_mod_ids
                            ):
                                discovered_mod_ids.add(dep.mod_id)

            next_frontier: list[PackageProject] = []

            # 1. Batch-fetch platform API project_ref dependencies.
            for source_type, project_ids in discovered_by_source.items():
                source = self._registry.get(source_type)
                fetched = await source.get_projects_batch(sorted(project_ids))
                for pid in sorted(project_ids):
                    fetched_proj = fetched.get(pid)
                    if fetched_proj is None:
                        warnings.append(
                            f"Dependency {source_type.value}:{pid} could not be fetched from source"
                        )
                        continue
                    dep_key = fetched_proj.ref.canonical_key
                    if dep_key not in catalog.projects:
                        catalog.projects[dep_key] = fetched_proj
                        catalog.register_project_aliases(dep_key, fetched_proj)
                        next_frontier.append(fetched_proj)
                        await self._events.emit(
                            ProgressEvent(
                                kind=EventKind.RESOLVE_PACKAGE,
                                message=f"Discovered dependency {fetched_proj.name}",
                                package=fetched_proj.slug,
                            )
                        )

            # 2. Resolve JAR-discovered mod_id dependencies that aren't already satisfied.
            for mod_id in sorted(discovered_mod_ids):
                if catalog.lookup_mod_id(mod_id) is not None:
                    continue
                resolved_proj = await self._resolve_mod_id(mod_id, manifest)
                if resolved_proj is None:
                    unresolved_mod_ids.add(mod_id.lower())
                    warnings.append(
                        f"Could not resolve JAR dependency mod_id {mod_id!r} "
                        "from configured sources"
                    )
                    continue
                dep_key = resolved_proj.ref.canonical_key
                catalog.mod_id_index[mod_id.lower()] = dep_key
                if dep_key not in catalog.projects:
                    catalog.projects[dep_key] = resolved_proj
                    catalog.register_project_aliases(dep_key, resolved_proj)
                    next_frontier.append(resolved_proj)
                    await self._events.emit(
                        ProgressEvent(
                            kind=EventKind.RESOLVE_PACKAGE,
                            message=f"Discovered JAR dependency {resolved_proj.name} ({mod_id})",
                            package=resolved_proj.slug,
                        )
                    )

            frontier = next_frontier

        return catalog, root_requirements, warnings

    async def _maybe_inspect_releases(
        self,
        project: PackageProject,
        releases: list[PackageRelease],
        catalog: _HydratedCatalog,
    ) -> tuple[list[PackageRelease], list[str]]:
        if self._inspector is None or self._inspect_mode == "never" or not releases:
            return releases, []

        source = self._registry.get(project.ref.source)
        warnings: list[str] = []
        updated = list(releases)
        inspected_count = 0

        for idx, release in enumerate(releases):
            if inspected_count >= _MAX_INSPECT_RELEASES_PER_PROJECT:
                break
            if release.primary_file is None or release.metadata_inspected:
                continue

            should_inspect = self._inspect_mode == "always" or (
                not source.capabilities.dependency_metadata
                or (not release.dependencies and not release.mod_ids)
            )
            if not should_inspect:
                continue

            inspected_count += 1
            try:
                enriched, jar_meta = await self._inspector.enrich_release(release)
                updated[idx] = enriched
                if jar_meta is not None:
                    catalog.jar_metadata[enriched.ref.release_key] = jar_meta
            except InspectionError as exc:
                warnings.append(
                    f"JAR inspection failed for {project.slug} {release.version_number}: {exc}"
                )

        return updated, warnings

    async def _resolve_mod_id(
        self, mod_id: str, manifest: ModManifest
    ) -> PackageProject | None:
        """Map a runtime ``mod_id`` (from a JAR manifest) to a provider ``PackageProject``."""
        candidates_to_try = list(
            dict.fromkeys([mod_id, mod_id.replace("_", "-"), mod_id.replace("-", "_")])
        )
        for ident in candidates_to_try:
            try:
                return await self._registry.resolve_project_with_fallback(
                    ident, priority=manifest.sources.order
                )
            except PackageNotFoundError:
                continue
            except SourceError:
                continue

        # Fallback: search capable providers and match normalized slug.
        norm_target = "".join(ch for ch in mod_id.lower() if ch.isalnum())
        try:
            search_results = await self._registry.search_all(
                SearchQuery(
                    query=mod_id,
                    game_version=manifest.instance.minecraft_version,
                    loader=manifest.instance.loader,
                    limit=5,
                ),
                sources=manifest.sources.order,
            )
        except SourceError:
            return None

        for result in search_results:
            for hit in result.hits:
                norm_slug = "".join(ch for ch in hit.slug.lower() if ch.isalnum())
                if norm_slug == norm_target:
                    return hit
        return None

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
            left_key = (left_cand.identifier, left_cand.release.ref.version_id or "")
            right_key = (right_cand.identifier, right_cand.release.ref.version_id or "")

            # Prefer backtracking the declaring package first; if it has no other
            # unblocked releases, try backtracking the conflicting target instead.
            left_alternatives = [
                r
                for r in catalog.releases.get(left_cand.identifier, ())
                if (left_cand.identifier, r.ref.version_id or "") not in blocked
                and (left_cand.identifier, r.ref.version_id or "") != left_key
            ]
            if left_alternatives:
                blocked.add(left_key)
            else:
                blocked.add(right_key)

        raise ResolutionError(
            f"Could not resolve mod incompatibilities: {last_conflict or 'unknown conflict'}",
            conflicts=[last_conflict] if last_conflict else [],
        )


def _find_incompatibility(
    mapping: Mapping[str, ModCandidate],
) -> tuple[ModCandidate, ModCandidate] | None:
    """Detect if any selected candidate declares an ``INCOMPATIBLE`` edge to another.

    Supports both platform ``project_ref`` incompatibilities and JAR-metadata
    ``mod_id`` + ``version_range`` incompatibilities (e.g. Fabric ``breaks``).
    """
    candidates_by_mod_id: dict[str, list[ModCandidate]] = {}
    for cand in mapping.values():
        keys = {cand.project.slug.lower(), *(m.lower() for m in cand.release.satisfied_mod_ids())}
        for key in keys:
            candidates_by_mod_id.setdefault(key, []).append(cand)

    for candidate in mapping.values():
        for dep in candidate.release.dependencies:
            if dep.kind is not DependencyKind.INCOMPATIBLE:
                continue

            targets: list[ModCandidate] = []
            if dep.project_ref is not None:
                other = mapping.get(dep.project_ref.canonical_key)
                if other is not None and (
                    dep.project_ref.version_id is None
                    or other.release.ref.version_id == dep.project_ref.version_id
                ):
                    targets.append(other)
            elif dep.mod_id is not None:
                targets.extend(candidates_by_mod_id.get(dep.mod_id.lower(), ()))

            for other in targets:
                if other.identifier == candidate.identifier:
                    continue
                if dep.version_range and not VersionRange.parse(dep.version_range).contains(
                    other.release.version_number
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
    by_mod_id = catalog.lookup_mod_id(override_key)
    if by_mod_id is not None:
        return by_mod_id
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
    resolved_loader_version: str | None = None,
    locked_loader: LockedLoader | None = None,
) -> Lockfile:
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
            dep_canonical: str | None = None
            if dep.project_ref is not None:
                dep_canonical = dep.project_ref.canonical_key
            elif dep.mod_id is not None:
                dep_canonical = catalog.lookup_mod_id(dep.mod_id)

            if dep_canonical is None or dep_canonical == canonical_id:
                continue
            dep_name = name_by_id.get(dep_canonical)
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
        loader_version=resolved_loader_version or manifest.instance.loader_version,
        loader_artifact=locked_loader,
        side=manifest.instance.side,
        packages=locked_packages,
    )
    return lockfile.canonicalized()


__all__ = [
    "Criterion",
    "DependencyResolver",
    "InspectMode",
    "ModCandidate",
    "ModRequirement",
    "ResolutionResult",
]
