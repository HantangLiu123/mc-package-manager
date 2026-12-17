"""Unified asynchronous ``PackageSource`` interface for mod providers."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from types import TracebackType
from typing import Self

from pydantic import BaseModel, ConfigDict

from mcpm.core.exceptions import PackageNotFoundError, UnsupportedCapabilityError
from mcpm.core.models.common import HashAlgorithm, ModLoader, ReleaseChannel, SourceType
from mcpm.core.models.package import (
    PackageProject,
    PackageRelease,
    SearchQuery,
    SearchResult,
)


class SourceCapabilities(BaseModel):
    """Declares which features a ``PackageSource`` implementation supports.

    Higher layers (solver, deduplicator, CLI/GUI search, JAR inspector) inspect
    these flags rather than hardcoding provider-specific checks.
    """

    model_config = ConfigDict(frozen=True)

    search: bool = True
    hash_lookup: bool = False
    supported_hash_algorithms: tuple[HashAlgorithm, ...] = ()
    batch_lookup: bool = False
    dependency_metadata: bool = True
    requires_api_key: bool = False
    supports_range_requests: bool = True

    def supports_hash(self, algorithm: HashAlgorithm) -> bool:
        """Return True if this provider can resolve files by the given hash algorithm."""
        return self.hash_lookup and algorithm in self.supported_hash_algorithms


class PackageSource(ABC):
    """Abstract base class for all mod distribution sources.

    Implementations (Modrinth, CurseForge, GitHub Releases, Direct URL) normalize
    provider-specific payloads into ``mcpm.core.models`` types and manage their
    own async HTTP client lifecycle via ``async with source:`` or ``await source.aclose()``.
    """

    @property
    @abstractmethod
    def source_type(self) -> SourceType:
        """Unique ``SourceType`` enum identifying this provider."""

    @property
    @abstractmethod
    def capabilities(self) -> SourceCapabilities:
        """Feature flags supported by this provider."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release underlying network resources (override if holding an ``httpx.AsyncClient``)."""
        return None

    async def search(self, query: SearchQuery) -> SearchResult:
        """Search for projects matching ``query``.

        Providers with ``capabilities.search == False`` (e.g., Direct URL) raise
        ``UnsupportedCapabilityError``.
        """
        raise UnsupportedCapabilityError(
            f"Source {self.source_type.value!r} does not support project search",
            source=self.source_type,
        )

    @abstractmethod
    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        """Fetch project-level metadata by provider project ID or slug.

        Raises:
            PackageNotFoundError: If no project matches ``project_id_or_slug``.
            SourceError: On network, authentication, or API failures.
        """

    async def get_projects_batch(
        self, project_ids: Sequence[str]
    ) -> dict[str, PackageProject]:
        """Fetch metadata for multiple projects in one call.

        Default implementation fans out concurrently via ``get_project`` and omits
        missing IDs. Providers with native bulk endpoints (Modrinth, CurseForge)
        should override this method for fewer round-trips.
        """
        unique_ids = list(dict.fromkeys(project_ids))
        if not unique_ids:
            return {}

        async def _fetch_one(pid: str) -> tuple[str, PackageProject | None]:
            try:
                return pid, await self.get_project(pid)
            except PackageNotFoundError:
                return pid, None

        results = await asyncio.gather(*(_fetch_one(pid) for pid in unique_ids))
        return {pid: project for pid, project in results if project is not None}

    @abstractmethod
    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        """List available releases for a project, optionally filtered by environment.

        Returned releases should be ordered newest-first when publication dates are known.
        """

    @abstractmethod
    async def get_release(
        self, project_id_or_slug: str, version_id: str
    ) -> PackageRelease:
        """Fetch a single release by project identifier and provider version ID."""

    async def lookup_by_hash(
        self,
        file_hash: str,
        algorithm: HashAlgorithm = "sha512",
    ) -> PackageRelease | None:
        """Resolve a local/remote artifact to a known release via its file hash.

        Returns ``None`` if the hash is unknown or the provider does not support
        the requested algorithm.
        """
        if not self.capabilities.supports_hash(algorithm):
            return None
        return None

    async def lookup_by_hashes_batch(
        self,
        hashes: Sequence[str],
        algorithm: HashAlgorithm = "sha512",
    ) -> dict[str, PackageRelease]:
        """Batch hash lookup for fast cross-platform deduplication and lock syncing.

        Providers with native batch hash endpoints (Modrinth ``/v2/version_files``,
        CurseForge ``/v1/fingerprints``) should override this method.
        """
        if not hashes or not self.capabilities.supports_hash(algorithm):
            return {}

        unique_hashes = list(dict.fromkeys(hashes))

        async def _lookup_one(digest: str) -> tuple[str, PackageRelease | None]:
            return digest, await self.lookup_by_hash(digest, algorithm=algorithm)

        results = await asyncio.gather(*(_lookup_one(digest) for digest in unique_hashes))
        return {digest: release for digest, release in results if release is not None}
