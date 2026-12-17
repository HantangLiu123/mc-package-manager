"""Registry and multi-source fallback coordinator for ``PackageSource`` providers."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import TracebackType
from typing import Self

from mcpm.core.exceptions import PackageNotFoundError, SourceError
from mcpm.core.models.common import FileHashes, HashAlgorithm, SourceType
from mcpm.core.models.package import PackageProject, PackageRelease, SearchQuery, SearchResult
from mcpm.core.sources.base import PackageSource

_HASH_PREFERENCE: tuple[HashAlgorithm, ...] = ("sha512", "sha256", "sha1", "murmur2")


class SourceRegistry:
    """Manages registered ``PackageSource`` providers and fallback resolution chains."""

    def __init__(self, sources: Sequence[PackageSource] = ()) -> None:
        self._sources: dict[SourceType, PackageSource] = {}
        for source in sources:
            self.register(source)

    def register(self, source: PackageSource) -> None:
        """Register or replace a provider for ``source.source_type``."""
        self._sources[source.source_type] = source

    def get(self, source_type: SourceType) -> PackageSource:
        """Retrieve a registered provider or raise ``SourceError``."""
        try:
            return self._sources[source_type]
        except KeyError as exc:
            msg = f"No PackageSource registered for {source_type.value!r}"
            raise SourceError(msg, source=source_type) from exc

    def available_types(self) -> list[SourceType]:
        """Return all registered source types in registration order."""
        return list(self._sources.keys())

    def ordered(self, priority: Sequence[SourceType] | None = None) -> list[PackageSource]:
        """Return registered sources ordered according to ``priority``."""
        if priority is None:
            return list(self._sources.values())
        return [
            self._sources[source_type]
            for source_type in priority
            if source_type in self._sources
        ]

    async def __aenter__(self) -> Self:
        for source in self._sources.values():
            await source.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close all registered providers concurrently."""
        if self._sources:
            await asyncio.gather(*(source.aclose() for source in self._sources.values()))

    async def resolve_project_with_fallback(
        self,
        identifier: str,
        *,
        preferred: SourceType | None = None,
        priority: Sequence[SourceType] | None = None,
    ) -> PackageProject:
        """Resolve a project identifier across the configured source fallback chain.

        If ``preferred`` is specified, it is queried first. On ``PackageNotFoundError``,
        the remaining sources in ``priority`` are tried in order.
        """
        candidates: list[PackageSource] = []
        seen: set[SourceType] = set()

        if preferred is not None and preferred in self._sources:
            candidates.append(self._sources[preferred])
            seen.add(preferred)

        for source in self.ordered(priority):
            if source.source_type not in seen:
                candidates.append(source)
                seen.add(source.source_type)

        if not candidates:
            raise SourceError("No package sources are registered in SourceRegistry")

        last_not_found: PackageNotFoundError | None = None
        for source in candidates:
            try:
                return await source.get_project(identifier)
            except PackageNotFoundError as exc:
                last_not_found = exc
                continue

        if last_not_found is not None:
            raise PackageNotFoundError(identifier) from last_not_found
        raise PackageNotFoundError(identifier)

    async def search_all(
        self,
        query: SearchQuery,
        *,
        sources: Sequence[SourceType] | None = None,
    ) -> list[SearchResult]:
        """Fan out a search query concurrently across all search-capable providers."""
        targets = [
            source
            for source in self.ordered(sources)
            if source.capabilities.search
        ]
        if not targets:
            return []
        return list(await asyncio.gather(*(source.search(query) for source in targets)))

    async def lookup_by_hashes(
        self,
        hashes: FileHashes,
        *,
        priority: Sequence[SourceType] | None = None,
    ) -> list[PackageRelease]:
        """Query all hash-capable providers to find matching releases for deduplication."""
        tasks: list[asyncio.Task[PackageRelease | None]] = []

        async def _query(
            source: PackageSource, digest: str, algorithm: HashAlgorithm
        ) -> PackageRelease | None:
            return await source.lookup_by_hash(digest, algorithm=algorithm)

        for source in self.ordered(priority):
            if not source.capabilities.hash_lookup:
                continue
            selected = _pick_matching_hash(hashes, source)
            if selected is None:
                continue
            algorithm, digest = selected
            tasks.append(asyncio.create_task(_query(source, digest, algorithm)))

        if not tasks:
            return []

        results = await asyncio.gather(*tasks)
        return [release for release in results if release is not None]


def _pick_matching_hash(
    hashes: FileHashes, source: PackageSource
) -> tuple[HashAlgorithm, str] | None:
    """Choose the strongest hash algorithm supported by both ``hashes`` and ``source``."""
    for algorithm in _HASH_PREFERENCE:
        if not source.capabilities.supports_hash(algorithm):
            continue
        value = getattr(hashes, algorithm)
        if value is not None:
            return algorithm, str(value)
    return None
