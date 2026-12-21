"""Tests for CurseForge Murmur2 fingerprinting and ``CurseForgeSource``."""

from __future__ import annotations

import httpx
import pytest
import respx

from mcpm.core.downloader import compute_curseforge_murmur2
from mcpm.core.exceptions import PackageNotFoundError, RateLimitError, SourceError
from mcpm.core.models import (
    DependencyKind,
    ModLoader,
    ReleaseChannel,
    SearchQuery,
    SideRequirement,
    SourceType,
)
from mcpm.core.sources import CURSEFORGE_API_BASE, CurseForgeSource

SHA1_SAMPLE = "c" * 40


def test_curseforge_murmur2_ignores_whitespace() -> None:
    compact = b"PK\x03\x04modpayload123456"
    spaced = b"PK\x03\x04 mod\tpayload\r\n123456 "
    fp_compact = compute_curseforge_murmur2(compact)
    fp_spaced = compute_curseforge_murmur2(spaced)
    assert fp_compact == fp_spaced
    assert 0 <= fp_compact <= 0xFFFFFFFF


def _cf_mod(mod_id: int = 394468, slug: str = "sodium") -> dict[str, object]:
    return {
        "id": mod_id,
        "slug": slug,
        "name": slug.capitalize(),
        "summary": "Fast rendering engine",
        "downloadCount": 987654,
        "dateModified": "2025-01-15T12:00:00Z",
        "authors": [{"name": "jellysquid3"}],
        "categories": [{"slug": "mc-optimization", "name": "Optimization"}],
        "logo": {"thumbnailUrl": "https://media.forgecdn.net/icon.png"},
        "links": {
            "websiteUrl": f"https://www.curseforge.com/minecraft/mc-mods/{slug}",
            "sourceUrl": f"https://github.com/CaffeineMC/{slug}",
        },
    }


def _cf_file(
    *,
    file_id: int = 555001,
    mod_id: int = 394468,
    filename: str = "sodium-fabric-0.6.5+mc1.21.4.jar",
    release_type: int = 1,
    fingerprint: int = 1122334455,
    download_url: str | None = "https://edge.forgecdn.net/files/555/001/sodium.jar",
    deps: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "id": file_id,
        "modId": mod_id,
        "displayName": filename,
        "fileName": filename,
        "releaseType": release_type,
        "fileDate": "2025-01-20T10:00:00Z",
        "fileLength": 2048,
        "downloadUrl": download_url,
        "fileFingerprint": fingerprint,
        "hashes": [{"value": SHA1_SAMPLE, "algo": 1}],
        "gameVersions": ["1.21.4", "Fabric", "Client"],
        "dependencies": deps or [],
    }


def test_curseforge_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CURSEFORGE_API_KEY", raising=False)
    with pytest.raises(SourceError, match="CURSEFORGE_API_KEY"):
        CurseForgeSource()


@pytest.mark.asyncio
async def test_curseforge_search_project_batch_releases_and_fingerprints() -> None:
    with respx.mock(base_url=CURSEFORGE_API_BASE) as router:
        router.get("/mods/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [_cf_mod(394468, "sodium")],
                    "pagination": {"index": 0, "pageSize": 10, "totalCount": 1},
                },
            )
        )
        router.get("/mods/394468").mock(
            return_value=httpx.Response(200, json={"data": _cf_mod(394468, "sodium")})
        )
        router.post("/mods").mock(
            return_value=httpx.Response(
                200,
                json={"data": [_cf_mod(394468, "sodium"), _cf_mod(306612, "fabric-api")]},
            )
        )
        router.get("/mods/394468/files").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        _cf_file(
                            file_id=555002,
                            filename="sodium-fabric-0.7.0-beta.1.jar",
                            release_type=2,
                        ),
                        _cf_file(
                            file_id=555001,
                            filename="sodium-fabric-0.6.5+mc1.21.4.jar",
                            release_type=1,
                            deps=[{"modId": 306612, "relationType": 3}],
                        ),
                    ]
                },
            )
        )
        router.post("/fingerprints/432").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "exactMatches": [
                            {
                                "id": 394468,
                                "file": _cf_file(file_id=555001, fingerprint=1122334455),
                            }
                        ]
                    }
                },
            )
        )

        async with CurseForgeSource(api_key="test-key") as source:
            search_res = await source.search(
                SearchQuery(query="sodium", game_version="1.21.4", loader=ModLoader.FABRIC)
            )
            assert search_res.total_hits == 1
            assert search_res.hits[0].ref.source is SourceType.CURSEFORGE
            assert search_res.hits[0].authors == ["jellysquid3"]

            by_id = await source.get_project("394468")
            assert by_id.slug == "sodium"

            by_slug = await source.get_project("sodium")
            assert by_slug.ref.project_id == "394468"

            batch = await source.get_projects_batch(["394468", "306612"])
            assert set(batch.keys()) == {"394468", "306612"}

            releases = await source.get_releases(
                "394468",
                game_version="1.21.4",
                loader=ModLoader.FABRIC,
                channels=[ReleaseChannel.RELEASE],
            )
            assert len(releases) == 1
            rel = releases[0]
            assert rel.ref.version_id == "555001"
            assert rel.version_number == "0.6.5+mc1.21.4"
            assert rel.environment.client is SideRequirement.REQUIRED
            assert rel.environment.server is SideRequirement.UNSUPPORTED
            assert rel.primary_file is not None
            assert rel.primary_file.hashes.sha1 == SHA1_SAMPLE
            assert rel.primary_file.hashes.murmur2 == 1122334455
            assert rel.dependencies[0].kind is DependencyKind.REQUIRED
            assert rel.dependencies[0].project_ref is not None
            assert rel.dependencies[0].project_ref.project_id == "306612"

            matched = await source.lookup_by_hash("1122334455", algorithm="murmur2")
            assert matched is not None
            assert matched.ref.version_id == "555001"
            assert await source.lookup_by_hash("deadbeef", algorithm="sha512") is None


@pytest.mark.asyncio
async def test_curseforge_error_handling() -> None:
    with respx.mock(base_url=CURSEFORGE_API_BASE) as router:
        router.get("/mods/999").mock(return_value=httpx.Response(404))
        router.get("/mods/403").mock(return_value=httpx.Response(403))
        router.get("/mods/429").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "15"})
        )

        async with CurseForgeSource(api_key="bad-key") as source:
            with pytest.raises(PackageNotFoundError):
                await source.get_project("999")
            with pytest.raises(SourceError) as auth_err:
                await source.get_project("403")
            assert auth_err.value.status_code == 403
            with pytest.raises(RateLimitError) as rl_err:
                await source.get_project("429")
            assert rl_err.value.retry_after_seconds == 15.0
