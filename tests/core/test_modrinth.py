"""Mocked HTTP tests for ``ModrinthSource`` using ``respx``."""

from __future__ import annotations

import httpx
import pytest
import respx

from mcpm.core.exceptions import PackageNotFoundError, RateLimitError, SourceError
from mcpm.core.models import (
    DependencyKind,
    ModLoader,
    ReleaseChannel,
    SearchQuery,
    SideRequirement,
    SourceType,
)
from mcpm.core.sources import MODRINTH_API_BASE, ModrinthSource

SHA512_SAMPLE = "a" * 128
SHA1_SAMPLE = "b" * 40


def _sample_project_payload(
    project_id: str = "AANobbMI", slug: str = "sodium"
) -> dict[str, object]:
    return {
        "id": project_id,
        "slug": slug,
        "title": slug.capitalize(),
        "description": "Fast rendering engine",
        "categories": ["optimization"],
        "client_side": "required",
        "server_side": "unsupported",
        "icon_url": "https://cdn.modrinth.com/icon.png",
        "source_url": "https://github.com/CaffeineMC/sodium",
        "downloads": 123456,
        "updated": "2025-01-10T12:00:00Z",
    }


def _sample_version_payload(
    *,
    version_id: str = "ver-1",
    project_id: str = "AANobbMI",
    version_number: str = "mc1.21.4-0.6.5-fabric",
    version_type: str = "release",
    date_published: str = "2025-01-12T10:00:00Z",
    deps: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "id": version_id,
        "project_id": project_id,
        "name": f"Sodium {version_number}",
        "version_number": version_number,
        "version_type": version_type,
        "game_versions": ["1.21.4"],
        "loaders": ["fabric", "quilt"],
        "date_published": date_published,
        "dependencies": deps or [],
        "files": [
            {
                "filename": f"sodium-{version_number}.jar",
                "url": f"https://cdn.modrinth.com/data/{project_id}/versions/{version_id}/sodium.jar",
                "size": 1024,
                "primary": True,
                "hashes": {"sha512": SHA512_SAMPLE, "sha1": SHA1_SAMPLE},
            }
        ],
    }


@pytest.mark.asyncio
async def test_modrinth_search_project_batch_and_releases() -> None:
    with respx.mock(base_url=MODRINTH_API_BASE) as router:
        router.get("/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "project_id": "AANobbMI",
                            "slug": "sodium",
                            "title": "Sodium",
                            "description": "Modern rendering engine",
                            "author": "jellysquid3",
                            "categories": ["optimization"],
                            "client_side": "required",
                            "server_side": "unsupported",
                            "downloads": 500000,
                            "date_modified": "2025-01-10T00:00:00Z",
                        }
                    ],
                    "offset": 0,
                    "limit": 10,
                    "total_hits": 1,
                },
            )
        )
        router.get("/project/sodium").mock(
            return_value=httpx.Response(200, json=_sample_project_payload())
        )
        router.get("/projects").mock(
            return_value=httpx.Response(
                200,
                json=[
                    _sample_project_payload("AANobbMI", "sodium"),
                    _sample_project_payload("P7dR8mSH", "fabric-api"),
                ],
            )
        )
        router.get("/project/AANobbMI/version").mock(
            return_value=httpx.Response(
                200,
                json=[
                    _sample_version_payload(
                        version_id="ver-old",
                        version_number="0.6.0",
                        date_published="2025-01-01T00:00:00Z",
                    ),
                    _sample_version_payload(
                        version_id="ver-beta",
                        version_number="0.7.0-beta.1",
                        version_type="beta",
                        date_published="2025-02-01T00:00:00Z",
                    ),
                    _sample_version_payload(
                        version_id="ver-new",
                        version_number="0.6.5",
                        date_published="2025-01-20T00:00:00Z",
                        deps=[
                            {
                                "project_id": "P7dR8mSH",
                                "version_id": None,
                                "dependency_type": "required",
                            }
                        ],
                    ),
                ],
            )
        )

        async with ModrinthSource() as source:
            search_res = await source.search(
                SearchQuery(
                    query="sodium",
                    game_version="1.21.4",
                    loader=ModLoader.FABRIC,
                    limit=10,
                )
            )
            assert search_res.total_hits == 1
            assert search_res.hits[0].slug == "sodium"
            assert search_res.hits[0].authors == ["jellysquid3"]

            project = await source.get_project("sodium")
            assert project.ref.source is SourceType.MODRINTH
            assert project.ref.project_id == "AANobbMI"
            assert project.environment.client is SideRequirement.REQUIRED
            assert project.environment.server is SideRequirement.UNSUPPORTED

            batch = await source.get_projects_batch(["AANobbMI", "P7dR8mSH"])
            assert set(batch.keys()) == {"AANobbMI", "P7dR8mSH"}

            releases = await source.get_releases(
                "AANobbMI",
                game_version="1.21.4",
                loader=ModLoader.FABRIC,
                channels=[ReleaseChannel.RELEASE],
            )
            assert [r.ref.version_id for r in releases] == ["ver-new", "ver-old"]
            assert releases[0].dependencies[0].kind is DependencyKind.REQUIRED
            assert releases[0].dependencies[0].project_ref is not None
            assert releases[0].dependencies[0].project_ref.project_id == "P7dR8mSH"


@pytest.mark.asyncio
async def test_modrinth_hash_lookups_and_errors() -> None:
    with respx.mock(base_url=MODRINTH_API_BASE) as router:
        router.get(f"/version_file/{SHA512_SAMPLE}").mock(
            return_value=httpx.Response(200, json=_sample_version_payload())
        )
        router.post("/version_files").mock(
            return_value=httpx.Response(200, json={SHA512_SAMPLE: _sample_version_payload()})
        )
        router.get("/project/does-not-exist").mock(return_value=httpx.Response(404))
        router.get("/project/rate-limited").mock(
            return_value=httpx.Response(429, headers={"X-Ratelimit-Reset": "42"})
        )
        router.get("/project/broken").mock(return_value=httpx.Response(503, text="unavailable"))

        async with ModrinthSource() as source:
            single = await source.lookup_by_hash(SHA512_SAMPLE, algorithm="sha512")
            assert single is not None
            assert single.ref.version_id == "ver-1"

            # Unsupported algorithm returns None cleanly
            assert await source.lookup_by_hash("12345", algorithm="murmur2") is None

            batch = await source.lookup_by_hashes_batch([SHA512_SAMPLE], algorithm="sha512")
            assert SHA512_SAMPLE in batch

            with pytest.raises(PackageNotFoundError):
                await source.get_project("does-not-exist")

            with pytest.raises(RateLimitError) as rl_exc:
                await source.get_project("rate-limited")
            assert rl_exc.value.retry_after_seconds == 42.0

            with pytest.raises(SourceError) as srv_exc:
                await source.get_project("broken")
            assert srv_exc.value.status_code == 503
