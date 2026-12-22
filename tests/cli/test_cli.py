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

        # 2. mcpm add sodium (--mods-only tests mod-only flow cleanly)
        res_add = runner.invoke(
            cli_module.app,
            ["add", "sodium", "--dir", str(project_dir), "--mods-only"],
        )
        assert res_add.exit_code == 0, res_add.output
        assert (project_dir / "mods.lock").is_file()
        assert (project_dir / "mods" / "sodium-0.6.0.jar").read_bytes() == JAR_V1

        # 3. mcpm install --frozen --mods-only (passes when lockfile is in sync)
        res_install = runner.invoke(
            cli_module.app,
            ["install", "--dir", str(project_dir), "--frozen", "--mods-only"],
        )
        assert res_install.exit_code == 0, res_install.output

        # 4. mcpm list
        res_list = runner.invoke(cli_module.app, ["list", "--dir", str(project_dir)])
        assert res_list.exit_code == 0, res_list.output
        assert "sodium" in res_list.output
        assert "0.6.0" in res_list.output

        # 5. mcpm update --mods-only (new release 0.6.5 appears -> upgrades and syncs mods/)
        versions_route.mock(return_value=httpx.Response(200, json=[v2_json, v1_json]))
        res_update = runner.invoke(
            cli_module.app, ["update", "--dir", str(project_dir), "--mods-only"]
        )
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
            ["add", direct_url, "--dir", str(project_dir), "--no-install", "--mods-only"],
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


def test_cli_loader_commands_and_default_on_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Callable

    from mcpm.core.loaders import (
        FABRIC_META_BASE,
        FabricLoaderProvider,
        LoaderInstaller,
        LoaderRegistry,
        default_profile_id,
    )
    from mcpm.core.models import ModLoader

    project_dir = tmp_path / "loader-pack"
    project_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    cache_dir = tmp_path / "cache"

    class _FakeClientBackend:
        def __init__(self) -> None:
            self.install_count = 0

        def install_client_loader(
            self,
            *,
            loader: ModLoader,
            mc_version: str,
            loader_version: str,
            runtime_dir: Path,
            java: Path | None,
            on_status: Callable[[str], None],
            on_progress: Callable[[int], None],
            on_max: Callable[[int], None],
        ) -> str:
            self.install_count += 1
            pid = default_profile_id(loader, mc_version, loader_version)
            ver_dir = runtime_dir / "versions" / pid
            ver_dir.mkdir(parents=True, exist_ok=True)
            (ver_dir / f"{pid}.json").write_text("{}", encoding="utf-8")
            return pid

    backend = _FakeClientBackend()
    monkeypatch.setattr(
        cli_module,
        "create_loader_registry",
        lambda: LoaderRegistry([FabricLoaderProvider()]),
    )
    monkeypatch.setattr(
        cli_module,
        "create_loader_installer",
        lambda *, cache_dir=cache_dir, event_sink=None: LoaderInstaller(
            cache=BlobCache(cache_dir),
            client_backend=backend,
            event_sink=event_sink,
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "create_download_manager",
        lambda *, cache_dir=cache_dir, event_sink=None: DownloadManager(
            cache=BlobCache(cache_dir),
            event_sink=event_sink,
        ),
    )

    runner.invoke(
        cli_module.app,
        ["init", "--dir", str(project_dir), "--mc", "1.21.4", "--loader", "fabric"],
    )

    server_jar = b"PK\x03\x04fabric-server-jar"
    with respx.mock() as router:
        router.get(f"{FABRIC_META_BASE}/versions/loader/1.21.4").mock(
            return_value=httpx.Response(
                200,
                json=[{"loader": {"version": "0.16.10", "stable": True}}],
            )
        )
        router.get(f"{FABRIC_META_BASE}/versions/installer").mock(
            return_value=httpx.Response(
                200,
                json=[{"version": "1.0.1", "stable": True}],
            )
        )
        router.get(f"{FABRIC_META_BASE}/versions/loader/1.21.4/0.16.10/1.0.1/server/jar").mock(
            return_value=httpx.Response(200, content=server_jar)
        )

        # 1. mcpm loader list
        res_list = runner.invoke(
            cli_module.app, ["loader", "list", "--mc", "1.21.4", "--loader", "fabric"]
        )
        assert res_list.exit_code == 0, res_list.output
        assert "0.16.10" in res_list.output

        # 2. Default-on mcpm install installs loader into shared runtime_dir
        res_install = runner.invoke(
            cli_module.app,
            ["install", "--dir", str(project_dir), "--game-dir", str(runtime_dir)],
        )
        assert res_install.exit_code == 0, res_install.output
        assert backend.install_count == 1
        assert (
            runtime_dir
            / "versions"
            / "fabric-loader-0.16.10-1.21.4"
            / "fabric-loader-0.16.10-1.21.4.json"
        ).is_file()

        # 3. Second install is idempotent (does not reinstall loader)
        res_install2 = runner.invoke(
            cli_module.app,
            ["install", "--dir", str(project_dir), "--game-dir", str(runtime_dir)],
        )
        assert res_install2.exit_code == 0, res_install2.output
        assert backend.install_count == 1

        # 4. mcpm loader download --side server
        out_dir = tmp_path / "dl"
        res_dl = runner.invoke(
            cli_module.app,
            [
                "loader",
                "download",
                "--dir",
                str(project_dir),
                "--side",
                "server",
                "--out",
                str(out_dir),
            ],
        )
        assert res_dl.exit_code == 0, res_dl.output
        expected_jar = out_dir / "fabric-server-mc.1.21.4-loader.0.16.10-launcher.1.0.1.jar"
        assert expected_jar.read_bytes() == server_jar


def test_cli_auth_and_launch_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from minecraft_launcher_lib.types import MinecraftOptions

    from mcpm.core.launcher import AuthManager, AuthStore, GameLauncher
    from mcpm.core.models import InstallSide, LockedLoader, Lockfile, ModLoader
    from mcpm.core.storage import save_lockfile

    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(
        cli_module,
        "create_auth_manager",
        lambda: AuthManager(store=AuthStore(auth_file)),
    )

    # 1. mcpm auth login --offline Steve / status / logout
    res_login = runner.invoke(cli_module.app, ["auth", "login", "--offline", "Steve"])
    assert res_login.exit_code == 0, res_login.output
    assert "Steve" in res_login.output

    res_status = runner.invoke(cli_module.app, ["auth", "status"])
    assert res_status.exit_code == 0, res_status.output
    assert "Steve" in res_status.output
    assert "offline" in res_status.output

    # 2. mcpm launch --skip-install --dry-run (client)
    project_dir = tmp_path / "launch-pack"
    project_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    profile_id = "fabric-loader-0.16.10-1.21.4"
    ver_dir = runtime_dir / "versions" / profile_id
    ver_dir.mkdir(parents=True)
    (ver_dir / f"{profile_id}.json").write_text("{}", encoding="utf-8")

    fake_java = tmp_path / ("java.exe" if sys.platform == "win32" else "java")
    fake_java.write_text("stub", encoding="utf-8")

    save_lockfile(
        Lockfile(
            manifest_hash="0" * 64,
            minecraft_version="1.21.4",
            loader=ModLoader.FABRIC,
            loader_version="0.16.10",
            loader_artifact=LockedLoader(
                loader=ModLoader.FABRIC,
                version="0.16.10",
                minecraft_version="1.21.4",
                side=InstallSide.CLIENT,
                artifact_kind="profile_json",
                filename=f"{profile_id}.json",
                url="https://meta.fabricmc.net/v2/versions/loader/1.21.4/0.16.10/profile/json",
                profile_id=profile_id,
            ),
            side=InstallSide.CLIENT,
        ),
        project_dir / "mods.lock",
    )

    class _FakeCmdBackend:
        def build_client_command(
            self,
            *,
            profile_id: str,
            runtime_dir: Path,
            options: MinecraftOptions,
        ) -> list[str]:
            return [
                str(options.get("executablePath", "java")),
                "-Xmx4096M",
                "--accessToken",
                "super-secret-live-token",
                profile_id,
            ]

    monkeypatch.setattr(
        cli_module,
        "create_game_launcher",
        lambda *, event_sink=None: GameLauncher(
            command_backend=_FakeCmdBackend(), event_sink=event_sink
        ),
    )

    res_launch = runner.invoke(
        cli_module.app,
        [
            "launch",
            "--dir",
            str(project_dir),
            "--game-dir",
            str(runtime_dir),
            "--java",
            str(fake_java),
            "--ram",
            "4096",
            "--skip-install",
            "--dry-run",
        ],
    )
    assert res_launch.exit_code == 0, res_launch.output
    assert profile_id in res_launch.output
    assert "Steve" in res_launch.output
    assert "super-secret-live-token" not in res_launch.output
    assert "<REDACTED>" in res_launch.output

    res_logout = runner.invoke(cli_module.app, ["auth", "logout"])
    assert res_logout.exit_code == 0, res_logout.output




