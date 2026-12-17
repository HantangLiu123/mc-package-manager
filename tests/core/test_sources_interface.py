"""Unit tests for the ``PackageSource`` interface and ``SourceRegistry``."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from mcpm.core.exceptions import PackageNotFoundError
from mcpm.core.models import (
    FileHashes,
    HashAlgorithm,
    ModLoader,
    PackageProject,
    PackageRelease,
    ProviderRef,
    ReleaseChannel,
    SearchQuery,
    SearchResult,
    SourceType,
)
from mcpm.core.sources import PackageSource, SourceCapabilities, SourceRegistry

SHA512_SAMPLE = "f" * 128


class _StubSource(PackageSource):
    def __init__(
        self,
        source_type: SourceType,
        capabilities: SourceCapabilities,
        projects: dict[str, PackageProject] | None = None,
        hash_index: dict[tuple[HashAlgorithm, str], PackageRelease] | None = None,
    ) -> None:
        self._source_type = source_type
        self._capabilities = capabilities
        self._projects = projects or {}
        self._hash_index = hash_index or {}
        self.closed = False

    @property
    def source_type(self) -> SourceType:
        return self._source_type

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._capabilities

    async def aclose(self) -> None:
        self.closed = True

    async def search(self, query: SearchQuery) -> SearchResult:
        hits = [
            project
            for project in self._projects.values()
            if query.query.lower() in project.name.lower()
        ]
        return SearchResult(
            source=self._source_type,
            query=query.query,
            hits=hits,
            total_hits=len(hits),
            limit=query.limit,
            offset=query.offset,
        )

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        try:
            return self._projects[project_id_or_slug]
        except KeyError as exc:
            raise PackageNotFoundError(project_id_or_slug, source=self._source_type) from exc

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        return []

    async def get_release(
        self, project_id_or_slug: str, version_id: str
    ) -> PackageRelease:
        raise PackageNotFoundError(f"{project_id_or_slug}@{version_id}", source=self._source_type)

    async def lookup_by_hash(
        self,
        file_hash: str,
        algorithm: HashAlgorithm = "sha512",
    ) -> PackageRelease | None:
        return self._hash_index.get((algorithm, file_hash))


@pytest.mark.asyncio
async def test_registry_fallback_search_and_hash_lookup() -> None:
    modrinth_project = PackageProject(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="AANobbMI", slug="sodium"),
        slug="sodium",
        name="Sodium",
    )
    curseforge_project = PackageProject(
        ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="999999", slug="cf-only"),
        slug="cf-only",
        name="CF Only Mod",
    )
    modrinth_release = PackageRelease(
        ref=ProviderRef(
            source=SourceType.MODRINTH,
            project_id="AANobbMI",
            slug="sodium",
            version_id="ver-1",
        ),
        version_number="0.6.5",
    )
    curseforge_release = PackageRelease(
        ref=ProviderRef(
            source=SourceType.CURSEFORGE,
            project_id="394468",
            slug="sodium",
            version_id="cf-file-1",
        ),
        version_number="0.6.5",
    )

    modrinth = _StubSource(
        SourceType.MODRINTH,
        SourceCapabilities(
            search=True,
            hash_lookup=True,
            supported_hash_algorithms=("sha512", "sha1"),
            batch_lookup=True,
        ),
        projects={"sodium": modrinth_project},
        hash_index={("sha512", SHA512_SAMPLE): modrinth_release},
    )
    curseforge = _StubSource(
        SourceType.CURSEFORGE,
        SourceCapabilities(
            search=True,
            hash_lookup=True,
            supported_hash_algorithms=("murmur2",),
            batch_lookup=True,
            requires_api_key=True,
        ),
        projects={"cf-only": curseforge_project},
        hash_index={("murmur2", "424242"): curseforge_release},
    )

    async with SourceRegistry([modrinth, curseforge]) as registry:
        # Fallback chain resolves CurseForge-only mod after Modrinth misses.
        resolved = await registry.resolve_project_with_fallback(
            "cf-only",
            priority=[SourceType.MODRINTH, SourceType.CURSEFORGE],
        )
        assert resolved.ref.source is SourceType.CURSEFORGE

        # Search fans out across capable providers.
        search_results = await registry.search_all(SearchQuery(query="sodium"))
        assert len(search_results) == 2
        assert search_results[0].hits[0].slug == "sodium"

        # Cross-source hash lookup matches both Modrinth (sha512) and CurseForge (murmur2).
        matches = await registry.lookup_by_hashes(
            FileHashes(sha512=SHA512_SAMPLE, murmur2=424242)
        )
        assert {release.ref.source for release in matches} == {
            SourceType.MODRINTH,
            SourceType.CURSEFORGE,
        }

    assert modrinth.closed
    assert curseforge.closed
