"""Tests for cross-platform deduplication and multi-source resolution."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from mcpm.core.dedup import deduplicate_packages, deduplicate_search_results
from mcpm.core.exceptions import PackageNotFoundError
from mcpm.core.models import (
    DependencyKind,
    DependencySpec,
    FileHashes,
    HashAlgorithm,
    InstanceConfig,
    LockedDependency,
    LockedPackage,
    ModEntry,
    ModLoader,
    ModManifest,
    PackageFile,
    PackageProject,
    PackageRelease,
    ProviderRef,
    ReleaseChannel,
    SearchResult,
    SourcePriorityConfig,
    SourceType,
)
from mcpm.core.solver import DependencyResolver
from mcpm.core.sources import PackageSource, SourceCapabilities, SourceRegistry

SHA512_FAPI = "a" * 128
SHA1_FAPI = "b" * 40
SHA512_MODA = "1" * 128
SHA1_MODA = "2" * 40
SHA1_MODB = "3" * 40
SHA512_MODB = "4" * 128


def test_deduplicate_search_results_merges_by_source_url_and_slug() -> None:
    mr_sodium = PackageProject(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="AANobbMI", slug="sodium"),
        slug="sodium",
        name="Sodium",
        source_url="https://github.com/CaffeineMC/sodium.git",
        downloads=1_000,
    )
    cf_sodium = PackageProject(
        ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="394468", slug="sodium"),
        slug="sodium",
        name="Sodium",
        source_url="https://github.com/CaffeineMC/sodium/",
        downloads=2_000,
    )
    cf_only = PackageProject(
        ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="777777", slug="jei"),
        slug="jei",
        name="Just Enough Items",
        downloads=5_000,
    )

    merged = deduplicate_search_results(
        [
            SearchResult(source=SourceType.CURSEFORGE, query="sodium", hits=[cf_sodium, cf_only]),
            SearchResult(source=SourceType.MODRINTH, query="sodium", hits=[mr_sodium]),
        ],
        priority=[SourceType.MODRINTH, SourceType.CURSEFORGE],
    )

    assert len(merged) == 2
    assert merged[0].ref.source is SourceType.MODRINTH
    assert merged[0].external_ids == {SourceType.CURSEFORGE: "394468"}
    assert merged[0].downloads == 3_000
    assert merged[1].ref.source is SourceType.CURSEFORGE


def test_deduplicate_packages_merges_hashes_mirrors_and_rewrites_edges() -> None:
    mr_fapi = LockedPackage(
        name="fabric-api",
        mod_ids=["fabric-api"],
        source=SourceType.MODRINTH,
        project_id="P7dR8mSH",
        version_id="mr-v1",
        version="0.110.0",
        filename="fabric-api-0.110.0.jar",
        url="https://cdn.modrinth.com/fabric-api.jar",
        size=1000,
        hashes=FileHashes(sha512=SHA512_FAPI, sha1=SHA1_FAPI),
        explicit=False,
    )
    cf_fapi = LockedPackage(
        name="fabric-api-306612",
        mod_ids=["fabric-api"],
        source=SourceType.CURSEFORGE,
        project_id="306612",
        version_id="cf-v1",
        version="0.110.0",
        filename="fabric-api-0.110.0.jar",
        url="https://edge.forgecdn.net/fabric-api.jar",
        size=1000,
        hashes=FileHashes(sha1=SHA1_FAPI, murmur2=987654321),
        explicit=False,
    )
    cf_mod = LockedPackage(
        name="cf-mod",
        source=SourceType.CURSEFORGE,
        project_id="500",
        version_id="cf-m1",
        version="1.0.0",
        filename="cf-mod.jar",
        url="https://edge.forgecdn.net/cf-mod.jar",
        size=500,
        hashes=FileHashes(sha1=SHA1_MODB, murmur2=111222),
        explicit=True,
        dependencies=[LockedDependency(name="fabric-api-306612", kind=DependencyKind.REQUIRED)],
    )

    deduped, warnings = deduplicate_packages(
        [mr_fapi, cf_fapi, cf_mod],
        source_priority=[SourceType.MODRINTH, SourceType.CURSEFORGE],
    )
    assert warnings == []
    by_name = {pkg.name: pkg for pkg in deduped}
    assert set(by_name.keys()) == {"fabric-api", "cf-mod"}

    winner = by_name["fabric-api"]
    assert winner.source is SourceType.MODRINTH
    assert winner.hashes.sha512 == SHA512_FAPI
    assert winner.hashes.sha1 == SHA1_FAPI
    assert winner.hashes.murmur2 == 987654321
    assert [str(u) for u in winner.fallback_urls] == ["https://edge.forgecdn.net/fabric-api.jar"]
    assert len(winner.alternate_refs) == 1
    assert winner.alternate_refs[0].source is SourceType.CURSEFORGE

    # Dependency edge on cf-mod was cleanly rewritten from fabric-api-306612 -> fabric-api
    assert by_name["cf-mod"].dependencies[0].name == "fabric-api"


def test_deduplicate_packages_warns_and_skips_mirror_on_hash_conflict() -> None:
    pkg_mr = LockedPackage(
        name="sodium",
        mod_ids=["sodium"],
        source=SourceType.MODRINTH,
        project_id="AANobbMI",
        version_id="mr-1",
        version="0.6.5",
        filename="sodium-0.6.5.jar",
        url="https://cdn.modrinth.com/sodium-0.6.5.jar",
        size=500,
        hashes=FileHashes(sha512=SHA512_MODA),
        explicit=True,
    )
    pkg_cf = LockedPackage(
        name="sodium-cf",
        mod_ids=["sodium"],
        source=SourceType.CURSEFORGE,
        project_id="394468",
        version_id="cf-1",
        version="0.6.4",
        filename="sodium-0.6.4.jar",
        url="https://edge.forgecdn.net/sodium-0.6.4.jar",
        size=490,
        hashes=FileHashes(sha512=SHA512_MODB),
        explicit=False,
    )

    deduped, warnings = deduplicate_packages(
        [pkg_mr, pkg_cf], source_priority=[SourceType.MODRINTH, SourceType.CURSEFORGE]
    )
    assert len(deduped) == 1
    assert len(warnings) == 1
    assert deduped[0].fallback_urls == []
    assert deduped[0].hashes.sha512 == SHA512_MODA


class _FakeProvider(PackageSource):
    def __init__(
        self,
        source_type: SourceType,
        capabilities: SourceCapabilities,
        projects: dict[str, PackageProject],
        releases: dict[str, list[PackageRelease]],
        hash_map: dict[tuple[HashAlgorithm, str], PackageRelease] | None = None,
    ) -> None:
        self._source_type = source_type
        self._capabilities = capabilities
        self._projects = projects
        self._by_slug = {p.slug: p for p in projects.values()}
        self._releases = releases
        self._hash_map = hash_map or {}

    @property
    def source_type(self) -> SourceType:
        return self._source_type

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._capabilities

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        if project_id_or_slug in self._projects:
            return self._projects[project_id_or_slug]
        if project_id_or_slug in self._by_slug:
            return self._by_slug[project_id_or_slug]
        raise PackageNotFoundError(project_id_or_slug, source=self._source_type)

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        project = await self.get_project(project_id_or_slug)
        return list(self._releases.get(project.ref.project_id, []))

    async def get_release(self, project_id_or_slug: str, version_id: str) -> PackageRelease:
        for rel in await self.get_releases(project_id_or_slug):
            if rel.ref.version_id == version_id:
                return rel
        raise PackageNotFoundError(version_id, source=self._source_type)

    async def lookup_by_hash(
        self, file_hash: str, algorithm: HashAlgorithm = "sha512"
    ) -> PackageRelease | None:
        return self._hash_map.get((algorithm, file_hash.lower()))


@pytest.mark.asyncio
async def test_multisource_resolver_deduplicates_shared_dep_and_enriches_mirrors() -> None:
    """Mod A (Modrinth) and Mod B (CurseForge) both require fabric-api (identical SHA-1).
    Mod B also has a Modrinth mirror discovered via SHA-1 hash lookup.
    """
    mr_fapi_rel = PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="P7dR8mSH", version_id="mr-fapi-1"),
        version_number="0.110.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="fabric-api-0.110.0.jar",
                url="https://cdn.modrinth.com/fabric-api.jar",
                size=1000,
                hashes=FileHashes(sha512=SHA512_FAPI, sha1=SHA1_FAPI),
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )
    mr_moda_rel = PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="MR_A", version_id="mr-a-1"),
        version_number="1.0.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="mod-a-1.0.0.jar",
                url="https://cdn.modrinth.com/mod-a.jar",
                size=500,
                hashes=FileHashes(sha512=SHA512_MODA, sha1=SHA1_MODA),
            )
        ],
        dependencies=[
            DependencySpec(
                project_ref=ProviderRef(source=SourceType.MODRINTH, project_id="P7dR8mSH"),
                kind=DependencyKind.REQUIRED,
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )
    mr_modb_mirror = PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="MR_B", version_id="mr-b-1"),
        version_number="2.0.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="mod-b-2.0.0.jar",
                url="https://cdn.modrinth.com/mod-b.jar",
                size=600,
                hashes=FileHashes(sha512=SHA512_MODB, sha1=SHA1_MODB),
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )

    cf_fapi_rel = PackageRelease(
        ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="306612", version_id="cf-fapi-1"),
        version_number="0.110.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="fabric-api-0.110.0.jar",
                url="https://edge.forgecdn.net/fabric-api.jar",
                size=1000,
                hashes=FileHashes(sha1=SHA1_FAPI, murmur2=777888),
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )
    cf_modb_rel = PackageRelease(
        ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="9001", version_id="cf-b-1"),
        version_number="2.0.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="mod-b-2.0.0.jar",
                url="https://edge.forgecdn.net/mod-b.jar",
                size=600,
                hashes=FileHashes(sha1=SHA1_MODB, murmur2=555666),
            )
        ],
        dependencies=[
            DependencySpec(
                project_ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="306612"),
                kind=DependencyKind.REQUIRED,
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )

    modrinth = _FakeProvider(
        SourceType.MODRINTH,
        SourceCapabilities(
            hash_lookup=True, supported_hash_algorithms=("sha512", "sha1"), batch_lookup=True
        ),
        projects={
            "MR_A": PackageProject(
                ref=ProviderRef(source=SourceType.MODRINTH, project_id="MR_A", slug="mod-a"),
                slug="mod-a",
                name="Mod A",
            ),
            "P7dR8mSH": PackageProject(
                ref=ProviderRef(
                    source=SourceType.MODRINTH, project_id="P7dR8mSH", slug="fabric-api"
                ),
                slug="fabric-api",
                name="Fabric API",
            ),
        },
        releases={"MR_A": [mr_moda_rel], "P7dR8mSH": [mr_fapi_rel]},
        hash_map={("sha1", SHA1_MODB): mr_modb_mirror, ("sha1", SHA1_FAPI): mr_fapi_rel},
    )
    curseforge = _FakeProvider(
        SourceType.CURSEFORGE,
        SourceCapabilities(
            hash_lookup=True, supported_hash_algorithms=("murmur2",), batch_lookup=True
        ),
        projects={
            "9001": PackageProject(
                ref=ProviderRef(source=SourceType.CURSEFORGE, project_id="9001", slug="mod-b"),
                slug="mod-b",
                name="Mod B",
            ),
            "306612": PackageProject(
                ref=ProviderRef(
                    source=SourceType.CURSEFORGE, project_id="306612", slug="fabric-api"
                ),
                slug="fabric-api",
                name="Fabric API",
            ),
        },
        releases={"9001": [cf_modb_rel], "306612": [cf_fapi_rel]},
    )

    manifest = ModManifest(
        instance=InstanceConfig(name="multi", minecraft_version="1.21.4", loader=ModLoader.FABRIC),
        sources=SourcePriorityConfig(order=[SourceType.MODRINTH, SourceType.CURSEFORGE]),
        mods={
            "mod-a": ModEntry(source=SourceType.MODRINTH, slug="mod-a"),
            "mod-b": ModEntry(source=SourceType.CURSEFORGE, slug="mod-b"),
        },
    )

    async with SourceRegistry([modrinth, curseforge]) as registry:
        result = await DependencyResolver(registry).resolve(manifest)

    by_name = result.lockfile.by_name()
    # fabric-api was collapsed into ONE package instead of two!
    assert set(by_name.keys()) == {"mod-a", "mod-b", "fabric-api"}

    fapi = by_name["fabric-api"]
    assert fapi.source is SourceType.MODRINTH
    assert fapi.hashes.sha512 == SHA512_FAPI
    assert fapi.hashes.murmur2 == 777888
    assert [str(u) for u in fapi.fallback_urls] == ["https://edge.forgecdn.net/fabric-api.jar"]

    # mod-b gained Modrinth mirror URL and SHA-512 via cross-platform hash enrichment!
    mod_b = by_name["mod-b"]
    assert mod_b.source is SourceType.CURSEFORGE
    assert mod_b.hashes.sha512 == SHA512_MODB
    assert [str(u) for u in mod_b.fallback_urls] == ["https://cdn.modrinth.com/mod-b.jar"]
    assert mod_b.dependencies[0].name == "fabric-api"
