"""Tests for ``GitHubReleasesSource`` and ``DirectUrlSource``."""

from __future__ import annotations

import httpx
import pytest
import respx

from mcpm.core.exceptions import PackageNotFoundError
from mcpm.core.models import ModLoader, ReleaseChannel, SearchQuery, SourceType
from mcpm.core.sources import GITHUB_API_BASE, DirectUrlSource, GitHubReleasesSource

SHA256_SAMPLE = "e" * 64


@pytest.mark.asyncio
async def test_github_releases_source_project_releases_and_loader_filtering() -> None:
    with respx.mock(base_url=GITHUB_API_BASE) as router:
        router.get("/search/repositories").mock(
            return_value=httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "items": [
                        {
                            "full_name": "CaffeineMC/sodium",
                            "name": "sodium",
                            "description": "Rendering optimization mod",
                            "owner": {"login": "CaffeineMC"},
                            "topics": ["minecraft", "fabric"],
                            "html_url": "https://github.com/CaffeineMC/sodium",
                            "stargazers_count": 5000,
                            "pushed_at": "2025-01-15T00:00:00Z",
                        }
                    ],
                },
            )
        )
        router.get("/repos/CaffeineMC/sodium").mock(
            return_value=httpx.Response(
                200,
                json={
                    "full_name": "CaffeineMC/sodium",
                    "name": "sodium",
                    "description": "Rendering optimization mod",
                    "owner": {"login": "CaffeineMC"},
                    "topics": ["minecraft", "fabric"],
                    "html_url": "https://github.com/CaffeineMC/sodium",
                    "stargazers_count": 5000,
                    "pushed_at": "2025-01-15T00:00:00Z",
                },
            )
        )
        router.get("/repos/CaffeineMC/sodium/releases").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": 1002,
                        "tag_name": "mc1.21.4-0.7.0-beta.1",
                        "name": "Sodium 0.7.0 Beta 1",
                        "prerelease": True,
                        "draft": False,
                        "published_at": "2025-02-01T00:00:00Z",
                        "assets": [
                            {
                                "name": "sodium-fabric-0.7.0-beta.1+mc1.21.4.jar",
                                "browser_download_url": "https://github.com/CaffeineMC/sodium/releases/download/v0.7/sodium-fabric.jar",
                                "size": 512,
                            }
                        ],
                    },
                    {
                        "id": 1001,
                        "tag_name": "mc1.21.4-0.6.5",
                        "name": "Sodium 0.6.5",
                        "prerelease": False,
                        "draft": False,
                        "published_at": "2025-01-20T00:00:00Z",
                        "assets": [
                            {
                                "name": "sodium-fabric-0.6.5+mc1.21.4-sources.jar",
                                "browser_download_url": "https://github.com/CaffeineMC/sodium/releases/download/v0.6.5/sources.jar",
                                "size": 100,
                            },
                            {
                                "name": "sodium-neoforge-0.6.5+mc1.21.4.jar",
                                "browser_download_url": "https://github.com/CaffeineMC/sodium/releases/download/v0.6.5/sodium-neoforge.jar",
                                "size": 900,
                            },
                            {
                                "name": "sodium-fabric-0.6.5+mc1.21.4.jar",
                                "browser_download_url": "https://github.com/CaffeineMC/sodium/releases/download/v0.6.5/sodium-fabric.jar",
                                "size": 800,
                                "digest": f"sha256:{SHA256_SAMPLE}",
                            },
                        ],
                    },
                ],
            )
        )

        async with GitHubReleasesSource() as source:
            # Bare slug without owner/repo raises PackageNotFoundError so fallback skips cleanly
            with pytest.raises(PackageNotFoundError):
                await source.get_project("sodium")

            search_res = await source.search(SearchQuery(query="sodium", loader=ModLoader.FABRIC))
            assert search_res.total_hits == 1
            assert search_res.hits[0].ref.project_id == "CaffeineMC/sodium"

            project = await source.get_project("https://github.com/CaffeineMC/sodium")
            assert project.ref.source is SourceType.GITHUB
            assert project.ref.project_id == "CaffeineMC/sodium"
            assert project.slug == "sodium"

            fabric_releases = await source.get_releases(
                "CaffeineMC/sodium",
                game_version="1.21.4",
                loader=ModLoader.FABRIC,
                channels=[ReleaseChannel.RELEASE],
            )
            assert len(fabric_releases) == 1
            rel = fabric_releases[0]
            assert rel.ref.version_id == "1001"
            assert rel.primary_file is not None
            assert rel.primary_file.filename == "sodium-fabric-0.6.5+mc1.21.4.jar"
            assert rel.primary_file.hashes.sha256 == SHA256_SAMPLE
            assert rel.loaders == [ModLoader.FABRIC]
            assert "1.21.4" in rel.game_versions

            neoforge_releases = await source.get_releases(
                "CaffeineMC/sodium",
                game_version="1.21.4",
                loader=ModLoader.NEOFORGE,
                channels=[ReleaseChannel.RELEASE],
            )
            assert len(neoforge_releases) == 1
            assert neoforge_releases[0].primary_file is not None
            assert "neoforge" in neoforge_releases[0].primary_file.filename


@pytest.mark.asyncio
async def test_direct_url_source_head_metadata() -> None:
    mod_url = "https://files.example.com/mods/custom-tweaks-1.4.2.jar"
    missing_url = "https://files.example.com/mods/missing.jar"

    with respx.mock() as router:
        router.head(mod_url).mock(
            return_value=httpx.Response(
                200,
                headers={
                    "Content-Length": "4096",
                    "ETag": '"etag-v142"',
                    "Content-Disposition": 'attachment; filename="custom-tweaks-1.4.2.jar"',
                },
            )
        )
        router.head(missing_url).mock(return_value=httpx.Response(404))

        async with DirectUrlSource() as source:
            with pytest.raises(PackageNotFoundError):
                await source.get_project("not-a-url")

            project = await source.get_project(mod_url)
            assert project.ref.source is SourceType.DIRECT
            assert project.slug == "custom-tweaks"

            releases = await source.get_releases(
                mod_url, game_version="1.21.4", loader=ModLoader.FABRIC
            )
            assert len(releases) == 1
            rel = releases[0]
            assert rel.ref.version_id == "etag-v142"
            assert rel.version_number == "1.4.2"
            assert rel.primary_file is not None
            assert rel.primary_file.size == 4096
            assert rel.supports(game_version="1.21.4", loader=ModLoader.FABRIC)

            with pytest.raises(PackageNotFoundError):
                await source.get_releases(missing_url)
