"""Cross-platform mod deduplication and multi-source mirror enrichment."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from pydantic import HttpUrl

from mcpm.core.exceptions import SourceError
from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    FileHashes,
    HashAlgorithm,
    ProviderRef,
    SideRequirement,
    SourceType,
)
from mcpm.core.models.lockfile import LockedDependency, LockedPackage, Lockfile
from mcpm.core.models.package import EmbeddedMod, PackageProject, PackageRelease, SearchResult
from mcpm.core.sources.base import PackageSource
from mcpm.core.sources.registry import SourceRegistry

_DEFAULT_PRIORITY: tuple[SourceType, ...] = (
    SourceType.MODRINTH,
    SourceType.CURSEFORGE,
    SourceType.GITHUB,
    SourceType.DIRECT,
)


def _source_rank(source: SourceType, priority: Sequence[SourceType] | None) -> int:
    order = tuple(priority) if priority else _DEFAULT_PRIORITY
    try:
        return order.index(source)
    except ValueError:
        return len(order)


def _normalize_source_url(url: HttpUrl | None) -> str | None:
    if url is None:
        return None
    text = str(url).strip().lower().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text


def _normalize_slug(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def deduplicate_search_results(
    results: Sequence[SearchResult],
    *,
    priority: Sequence[SourceType] | None = None,
) -> list[PackageProject]:
    """Merge identical projects returned across multiple ``PackageSource`` search queries.

    Matches projects by normalized ``source_url`` or normalized ``(slug, name)``,
    keeping the highest-priority provider as primary and recording secondary IDs
    in ``PackageProject.external_ids``.
    """
    ordered_results = sorted(
        results, key=lambda res: _source_rank(res.source, priority)
    )
    merged: list[PackageProject] = []
    by_source_url: dict[str, int] = {}
    by_slug_key: dict[str, int] = {}

    for result in ordered_results:
        for hit in result.hits:
            norm_url = _normalize_source_url(hit.source_url)
            slug_key = _normalize_slug(hit.slug)
            name_key = _normalize_slug(hit.name)

            match_idx: int | None = None
            if norm_url and norm_url in by_source_url:
                match_idx = by_source_url[norm_url]
            elif slug_key and slug_key in by_slug_key:
                existing = merged[by_slug_key[slug_key]]
                if (
                    existing.ref.source is not hit.ref.source
                    and (
                        _normalize_slug(existing.name) == name_key
                        or _normalize_slug(existing.slug) == slug_key
                    )
                ):
                    match_idx = by_slug_key[slug_key]

            if match_idx is None:
                idx = len(merged)
                merged.append(hit)
                if norm_url:
                    by_source_url[norm_url] = idx
                if slug_key and slug_key not in by_slug_key:
                    by_slug_key[slug_key] = idx
            else:
                primary = merged[match_idx]
                if hit.ref.source is primary.ref.source:
                    continue
                ext_ids = dict(primary.external_ids)
                ext_ids[hit.ref.source] = hit.ref.project_id
                merged[match_idx] = primary.model_copy(
                    update={
                        "external_ids": ext_ids,
                        "icon_url": primary.icon_url or hit.icon_url,
                        "source_url": primary.source_url or hit.source_url,
                        "downloads": (
                            (primary.downloads or 0) + (hit.downloads or 0)
                            if (primary.downloads is not None or hit.downloads is not None)
                            else None
                        ),
                    }
                )
                if norm_url and norm_url not in by_source_url:
                    by_source_url[norm_url] = match_idx

    return merged


def deduplicate_packages(
    packages: Sequence[LockedPackage],
    *,
    source_priority: Sequence[SourceType] | None = None,
) -> tuple[list[LockedPackage], list[str]]:
    """Collapse duplicate ``LockedPackage`` entries across providers using hashes and mod IDs.

    Returns ``(deduplicated_packages, warnings)``.
    """
    items = list(packages)
    count = len(items)
    if count <= 1:
        return items, []

    parent = list(range(count))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(count):
        for j in range(i + 1, count):
            if _are_equivalent(items[i], items[j]):
                union(i, j)

    clusters: dict[int, list[LockedPackage]] = {}
    for idx, pkg in enumerate(items):
        clusters.setdefault(find(idx), []).append(pkg)

    warnings: list[str] = []
    rename_map: dict[str, str] = {}
    merged_packages: list[LockedPackage] = []

    for cluster in clusters.values():
        if len(cluster) == 1:
            merged_packages.append(cluster[0])
            continue

        ranked = sorted(
            cluster,
            key=lambda p: (
                _source_rank(p.source, source_priority),
                0 if p.explicit else 1,
                0 if p.hashes.sha512 is not None else 1,
                p.name.lower(),
            ),
        )
        winner = ranked[0]
        others = ranked[1:]
        combined, cluster_warnings = _merge_cluster(winner, others)
        warnings.extend(cluster_warnings)
        merged_packages.append(combined)

        for other in others:
            if other.name != combined.name:
                rename_map[other.name] = combined.name

    if rename_map:
        rewritten: list[LockedPackage] = []
        for pkg in merged_packages:
            seen_edges: set[tuple[str, DependencyKind]] = set()
            new_deps: list[LockedDependency] = []
            for dep in pkg.dependencies:
                target_name = rename_map.get(dep.name, dep.name)
                if target_name == pkg.name:
                    continue
                key = (target_name, dep.kind)
                if key not in seen_edges:
                    seen_edges.add(key)
                    new_deps.append(LockedDependency(name=target_name, kind=dep.kind))
            rewritten.append(pkg.model_copy(update={"dependencies": new_deps}))
        merged_packages = rewritten

    return merged_packages, warnings


def _are_equivalent(left: LockedPackage, right: LockedPackage) -> bool:
    # 1. Exact file hash match (strongest cross-platform signal).
    if left.hashes.matches(right.hashes) is True:
        return True

    # 2. Shared runtime mod_id or provides alias.
    left_ids = {m.lower() for m in (*left.mod_ids, *left.provides)}
    right_ids = {m.lower() for m in (*right.mod_ids, *right.provides)}
    if left_ids and right_ids and (left_ids & right_ids):
        return True

    # 3. Shared provider coordinate via primary or alternate_refs.
    left_refs = {left.ref.canonical_key, *(ref.canonical_key for ref in left.alternate_refs)}
    right_refs = {right.ref.canonical_key, *(ref.canonical_key for ref in right.alternate_refs)}
    return bool(left_refs & right_refs)


def _merge_cluster(
    winner: LockedPackage,
    others: Sequence[LockedPackage],
) -> tuple[LockedPackage, list[str]]:
    warnings: list[str] = []
    hashes: FileHashes = winner.hashes
    fallback_urls: list[HttpUrl] = list(winner.fallback_urls)
    seen_urls: set[str] = {str(winner.url), *(str(u) for u in fallback_urls)}

    alt_refs: list[ProviderRef] = list(winner.alternate_refs)
    seen_ref_keys: set[str] = {winner.ref.release_key, *(r.release_key for r in alt_refs)}

    mod_ids = set(winner.mod_ids)
    provides = set(winner.provides)
    explicit = winner.explicit
    env = winner.environment

    embedded_by_id: dict[str, EmbeddedMod] = {e.mod_id: e for e in winner.embedded_mods}
    deps_seen: set[tuple[str, DependencyKind]] = {
        (d.name, d.kind) for d in winner.dependencies
    }
    dependencies: list[LockedDependency] = list(winner.dependencies)

    for other in others:
        explicit = explicit or other.explicit
        mod_ids.update(other.mod_ids)
        provides.update(other.provides)
        for emb in other.embedded_mods:
            embedded_by_id.setdefault(emb.mod_id, emb)

        env = EnvironmentSupport(
            client=(
                env.client
                if env.client is not SideRequirement.UNKNOWN
                else other.environment.client
            ),
            server=(
                env.server
                if env.server is not SideRequirement.UNKNOWN
                else other.environment.server
            ),
        )

        hash_match = hashes.matches(other.hashes)
        if hash_match is False:
            warnings.append(
                f"Deduplicated {other.name} ({other.source.value}:{other.project_id}) into "
                f"{winner.name} ({winner.source.value}:{winner.project_id}) via mod ID/ref; "
                "file hashes differed so secondary URL was not added as a fallback mirror"
            )
        else:
            hashes = hashes.merge(other.hashes)
            for url in other.all_download_urls():
                url_str = str(url)
                if url_str not in seen_urls:
                    seen_urls.add(url_str)
                    fallback_urls.append(url)

        for candidate_ref in (other.ref, *other.alternate_refs):
            if candidate_ref.release_key not in seen_ref_keys:
                seen_ref_keys.add(candidate_ref.release_key)
                alt_refs.append(candidate_ref)

        for dep in other.dependencies:
            key = (dep.name, dep.kind)
            if key not in deps_seen:
                deps_seen.add(key)
                dependencies.append(dep)

    merged = winner.model_copy(
        update={
            "hashes": hashes,
            "fallback_urls": fallback_urls,
            "alternate_refs": alt_refs,
            "mod_ids": sorted(mod_ids),
            "provides": sorted(provides),
            "explicit": explicit,
            "environment": env,
            "embedded_mods": sorted(embedded_by_id.values(), key=lambda e: e.mod_id),
            "dependencies": dependencies,
        }
    )
    return merged, warnings


class CrossPlatformDeduplicator:
    """Enriches locked packages with cross-platform mirrors and deduplicates across sources."""

    def __init__(self, registry: SourceRegistry) -> None:
        self._registry = registry

    async def enrich_and_deduplicate(
        self,
        lockfile: Lockfile,
        *,
        source_priority: Sequence[SourceType] | None = None,
    ) -> tuple[Lockfile, list[str]]:
        """Query secondary hash-capable sources for mirrors and merge duplicate packages."""
        warnings: list[str] = []
        enriched_packages = list(lockfile.packages)

        hash_sources = [
            src
            for src in self._registry.ordered(source_priority)
            if src.capabilities.hash_lookup
        ]
        if len(hash_sources) > 0 and enriched_packages:
            enriched_packages, enrich_warnings = await self._enrich_with_mirrors(
                enriched_packages, hash_sources
            )
            warnings.extend(enrich_warnings)

        deduped_packages, dedup_warnings = deduplicate_packages(
            enriched_packages,
            source_priority=source_priority,
        )
        warnings.extend(dedup_warnings)

        updated = lockfile.model_copy(update={"packages": deduped_packages}).canonicalized()
        return updated, warnings

    async def _enrich_with_mirrors(
        self,
        packages: list[LockedPackage],
        hash_sources: Sequence[PackageSource],
    ) -> tuple[list[LockedPackage], list[str]]:
        warnings: list[str] = []

        # Build batch lookup requests per (source, algorithm).
        async def _lookup_for_source(
            source: PackageSource,
        ) -> tuple[SourceType, dict[int, PackageRelease], str | None]:
            alg_to_indices: dict[HashAlgorithm, list[tuple[int, str]]] = {}
            for idx, pkg in enumerate(packages):
                if pkg.source is source.source_type:
                    continue
                chosen = _pick_algorithm_for_package(pkg.hashes, source)
                if chosen is not None:
                    alg, digest = chosen
                    alg_to_indices.setdefault(alg, []).append((idx, digest))

            if not alg_to_indices:
                return source.source_type, {}, None

            matches_by_idx: dict[int, PackageRelease] = {}
            try:
                for alg, pairs in alg_to_indices.items():
                    digests = [digest for _, digest in pairs]
                    found = await source.lookup_by_hashes_batch(digests, algorithm=alg)
                    for idx, digest in pairs:
                        release = found.get(digest.lower()) or found.get(digest)
                        if release is not None:
                            matches_by_idx[idx] = release
            except SourceError as exc:
                return (
                    source.source_type,
                    matches_by_idx,
                    f"Mirror hash lookup skipped for {source.source_type.value}: {exc}",
                )
            return source.source_type, matches_by_idx, None

        source_results = await asyncio.gather(*(_lookup_for_source(src) for src in hash_sources))

        updated = list(packages)
        for _source_type, matches_by_idx, warning in source_results:
            if warning:
                warnings.append(warning)
            for idx, mirror_release in matches_by_idx.items():
                updated[idx] = _attach_mirror(updated[idx], mirror_release)

        return updated, warnings


def _pick_algorithm_for_package(
    hashes: FileHashes, source: PackageSource
) -> tuple[HashAlgorithm, str] | None:
    for alg in ("sha512", "sha256", "sha1", "murmur2"):
        if not source.capabilities.supports_hash(alg):
            continue
        value = getattr(hashes, alg)
        if value is not None:
            return alg, str(value)
    return None


def _attach_mirror(pkg: LockedPackage, mirror: PackageRelease) -> LockedPackage:
    alt_refs = list(pkg.alternate_refs)
    seen_refs = {pkg.ref.release_key, *(ref.release_key for ref in alt_refs)}
    if mirror.ref.release_key not in seen_refs:
        alt_refs.append(mirror.ref)

    hashes = pkg.hashes
    fallback_urls = list(pkg.fallback_urls)
    seen_urls = {str(pkg.url), *(str(u) for u in fallback_urls)}

    mirror_file = mirror.primary_file
    if mirror_file is not None and hashes.matches(mirror_file.hashes) is not False:
        hashes = hashes.merge(mirror_file.hashes)
        mirror_url_str = str(mirror_file.url)
        if mirror_url_str not in seen_urls:
            fallback_urls.append(mirror_file.url)

    return pkg.model_copy(
        update={
            "hashes": hashes,
            "fallback_urls": fallback_urls,
            "alternate_refs": alt_refs,
        }
    )
