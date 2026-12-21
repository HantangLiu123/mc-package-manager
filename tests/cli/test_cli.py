"""End-to-end Typer CLI tests for ``init``, ``add``, ``install``, ``update``, and ``list``."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from mcpm.cli import app as cli_module
from mcpm.core.downloader import BlobCache, DownloadManager
from mcpm.core.sources import MODRINTH_API_BASE, ModrinthSource, SourceRegistry

runner = CliRunner()

JAR_V1 = b"PK\x03\x04sodium-0.6.0-payload"
JAR_V2 = b"PK\x03\x04sodium-0.6.5-payload"


def _sha512(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def test_cli_init_add_install_frozen_update_and_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_dir = tmp_path / "my-pack"
    project_dir.mkdir()
    cache_dir = tmp_path / "cache"

    # 1. mcpm init
    res_init = runner.invoke(
        cli_module.app,
        ["init", "--dir", str(project_dir), "--mc", "1.21.4", "--loader", "fabric"],
    )
    assert res_init.exit_code == 0, res_init.output
    assert (project_dir / "modlist.toml").is_file()

    # Re-running init without --force fails cleanly
    res_init_dup = runner.invoke(cli_module.app, ["init", "--dir", str(project_dir)])
    assert res_init_dup.exit_code == 1

    # Inject a test cache directory so tests never touch the user's real cache
    monkeypatch.setattr(
        cli_module,
        "create_download_manager",
        lambda *, cache_dir=cache_dir, event_sink=None: DownloadManager(
            cache=BlobCache(cache_dir),
            event_sink=event_sink,
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "create_registry",
        lambda: SourceRegistry([ModrinthSource()]),
    )

    project_json = {
        "id": "AANobbMI",
        "slug": "sodium",
        "title": "Sodium",
        "description": "Rendering engine",
        "categories": ["optimization"],
        "client_side": "required",
        "server_side": "unsupported",
        "downloads": 1000,
        "updated": "2025-01-10T00:00:00Z",
    }
    v1_json = {
        "id": "ver-1",
        "project_id": "AANobbMI",
        "name": "Sodium 0.6.0",
        "version_number": "0.6.0",
        "version_type": "release",
        "game_versions": ["1.21.4"],
        "loaders": ["fabric"],
        "date_published": "2025-01-10T00:00:00Z",
        "dependencies": [],
        "files": [
            {
                "filename": "sodium-0.6.0.jar",
                "url": "https://cdn.modrinth.com/sodium-0.6.0.jar",
                "size": len(JAR_V1),
                "primary": True,
                "hashes": {"sha512": _sha512(JAR_V1)},
            }
        ],
    }
    v2_json = {
        "id": "ver-2",
        "project_id": "AANobbMI",
        "name": "Sodium 0.6.5",
        "version_number": "0.6.5",
        "version_type": "release",
        "game_versions": ["1.21.4"],
        "loaders": ["fabric"],
        "date_published": "2025-02-10T00:00:00Z",
        "dependencies": [],
        "files": [
            {
                "filename": "sodium-0.6.5.jar",
                "url": "https://cdn.modrinth.com/sodium-0.6.5.jar",
                "size": len(JAR_V2),
                "primary": True,
                "hashes": {"sha512": _sha512(JAR_V2)},
            }
        ],
    }

    with respx.mock() as router:
        router.get(f"{MODRINTH_API_BASE}/project/sodium").mock(
            return_value=httpx.Response(200, json=project_json)
        )
        router.get(f"{MODRINTH_API_BASE}/project/AANobbMI").mock(
            return_value=httpx.Response(200, json=project_json)
        )
        versions_route = router.get(f"{MODRINTH_API_BASE}/project/AANobbMI/version").mock(
            return_value=httpx.Response(200, json=[v1_json])
        )
        router.get("https://cdn.modrinth.com/sodium-0.6.0.jar").mock(
            return_value=httpx.Response(200, content=JAR_V1)
        )
        router.get("https://cdn.modrinth.com/sodium-0.6.5.jar").mock(
            return_value=httpx.Response(200, content=JAR_V2)
        )

        # 2. mcpm add sodium
        res_add = runner.invoke(
            cli_module.app,
            ["add", "sodium", "--dir", str(project_dir)],
        )
        assert res_add.exit_code == 0, res_add.output
        assert (project_dir / "mods.lock").is_file()
        assert (project_dir / "mods" / "sodium-0.6.0.jar").read_bytes() == JAR_V1

        # 3. mcpm install --frozen (passes when lockfile is in sync)
        res_install = runner.invoke(
            cli_module.app,
            ["install", "--dir", str(project_dir), "--frozen"],
        )
        assert res_install.exit_code == 0, res_install.output

        # 4. mcpm list
        res_list = runner.invoke(cli_module.app, ["list", "--dir", str(project_dir)])
        assert res_list.exit_code == 0, res_list.output
        assert "sodium" in res_list.output
        assert "0.6.0" in res_list.output

        # 5. mcpm update (new release 0.6.5 appears -> upgrades and syncs mods/)
        versions_route.mock(return_value=httpx.Response(200, json=[v2_json, v1_json]))
        res_update = runner.invoke(cli_module.app, ["update", "--dir", str(project_dir)])
        assert res_update.exit_code == 0, res_update.output
        assert "0.6.5" in res_update.output
        assert (project_dir / "mods" / "sodium-0.6.5.jar").read_bytes() == JAR_V2
        assert not (project_dir / "mods" / "sodium-0.6.0.jar").exists()


def test_cli_add_direct_url_and_multisource_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcpm.core.sources import CURSEFORGE_API_BASE, CurseForgeSource, DirectUrlSource

    project_dir = tmp_path / "direct-pack"
    project_dir.mkdir()
    runner.invoke(cli_module.app, ["init", "--dir", str(project_dir), "--mc", "1.21.4"])

    monkeypatch.setattr(
        cli_module,
        "create_registry",
        lambda: SourceRegistry(
            [ModrinthSource(), CurseForgeSource(api_key="k"), DirectUrlSource()]
        ),
    )

    direct_url = "https://cdn.example.com/custom-mod-1.2.3.jar"
    import io
    import json
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps({"id": "custom-mod", "version": "1.2.3"}))
    direct_jar = buf.getvalue()

    with respx.mock() as router:
        router.head(direct_url).mock(
            return_value=httpx.Response(
                200, headers={"Content-Length": str(len(direct_jar)), "ETag": '"v123"'}
            )
        )
        router.get(direct_url).mock(return_value=httpx.Response(200, content=direct_jar))
        router.get(f"{MODRINTH_API_BASE}/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "project_id": "AANobbMI",
                            "slug": "sodium",
                            "title": "Sodium",
                            "description": "Fast renderer",
                            "downloads": 1000,
                        }
                    ],
                    "offset": 0,
                    "limit": 10,
                    "total_hits": 1,
                },
            )
        )
        router.get(f"{CURSEFORGE_API_BASE}/mods/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 394468,
                            "slug": "sodium",
                            "name": "Sodium",
                            "summary": "Fast renderer",
                            "downloadCount": 2000,
                        }
                    ],
                    "pagination": {"index": 0, "pageSize": 10, "totalCount": 1},
                },
            )
        )

        res_add = runner.invoke(
            cli_module.app,
            ["add", direct_url, "--dir", str(project_dir), "--no-install"],
        )
        assert res_add.exit_code == 0, res_add.output
        assert "custom-mod" in (project_dir / "modlist.toml").read_text(encoding="utf-8")
        assert (project_dir / "mods.lock").is_file()

        res_search = runner.invoke(cli_module.app, ["search", "sodium"])
        assert res_search.exit_code == 0, res_search.output
        assert "modrinth, curseforge" in res_search.output


def test_cli_inspect_local_jar(tmp_path: Path) -> None:
    import json
    import zipfile

    jar_path = tmp_path / "sample-mod-1.0.0.jar"
    with zipfile.ZipFile(jar_path, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            json.dumps(
                {
                    "id": "sample-mod",
                    "version": "1.0.0",
                    "environment": "client",
                    "depends": {"fabric-api": ">=0.110.0"},
                }
            ),
        )

    res = runner.invoke(cli_module.app, ["inspect", str(jar_path)])
    assert res.exit_code == 0, res.output
    assert "sample-mod" in res.output
    assert "fabric-api" in res.output
    assert ">=0.110.0" in res.output


