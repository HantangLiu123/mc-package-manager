"""Tests for mod loader providers, ``LoaderInstaller``, and solver integration."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from mcpm.core.downloader import BlobCache
from mcpm.core.exceptions import (
    HashMismatchError,
    JavaNotFoundError,
    LoaderError,
    PackageNotFoundError,
    ResolutionError,
)
from mcpm.core.inspector import JarInspector
from mcpm.core.loaders import (
    FABRIC_META_BASE,
    FORGE_MAVEN_BASE,
    FORGE_PROMOTIONS_URL,
    NEOFORGE_MAVEN_BASE,
    QUILT_META_BASE,
    FabricLoaderProvider,
    ForgeLoaderProvider,
    LoaderInstaller,
    LoaderRegistry,
    NeoForgeLoaderProvider,
    QuiltLoaderProvider,
    default_profile_id,
)
from mcpm.core.models import (
    FileHashes,
    InstallSide,
    InstanceConfig,
    ModEntry,
    ModLoader,
    ModManifest,
    PackageFile,
    PackageProject,
    PackageRelease,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)
from mcpm.core.solver import DependencyResolver
from mcpm.core.sources import PackageSource, SourceCapabilities, SourceRegistry


@pytest.mark.asyncio
async def test_fabric_and_quilt_loader_providers() -> None:
    with respx.mock() as router:
        router.get(f"{FABRIC_META_BASE}/versions/loader/1.21.4").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"loader": {"version": "0.16.10", "stable": True}},
                    {"loader": {"version": "0.16.5", "stable": True}},
                    {"loader": {"version": "0.17.0-beta.1", "stable": False}},
                ],
            )
        )
        router.get(f"{FABRIC_META_BASE}/versions/installer").mock(
            return_value=httpx.Response(
                200,
                json=[{"version": "1.0.1", "stable": True}],
            )
        )
        router.get(f"{QUILT_META_BASE}/versions/loader/1.21.4").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"loader": {"version": "0.28.0-beta.1"}},
                    {"loader": {"version": "0.27.1"}},
                ],
            )
        )
        router.get(f"{QUILT_META_BASE}/versions/installer").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "version": "0.12.0",
                        "url": "https://maven.quiltmc.org/quilt-installer-0.12.0.jar",
                    }
                ],
            )
        )

        async with FabricLoaderProvider() as fabric, QuiltLoaderProvider() as quilt:
            fab_versions = await fabric.list_versions("1.21.4", stable_only=True)
            assert [v.version for v in fab_versions] == ["0.16.10", "0.16.5"]
            assert fab_versions[0].recommended is True

            resolved = await fabric.resolve_version("1.21.4", constraints=[">=0.16.0 <0.16.8"])
            assert resolved.version == "0.16.5"

            with pytest.raises(LoaderError, match="does not satisfy"):
                await fabric.resolve_version("1.21.4", pinned="0.16.5", constraints=[">=0.16.10"])

            client_art = await fabric.get_artifact("1.21.4", "0.16.10", side=InstallSide.CLIENT)
            assert client_art.artifact_kind == "profile_json"
            assert client_art.profile_id == "fabric-loader-0.16.10-1.21.4"

            server_art = await fabric.get_artifact("1.21.4", "0.16.10", side=InstallSide.SERVER)
            assert server_art.artifact_kind == "server_jar"
            assert server_art.installer_version == "1.0.1"
            assert str(server_art.url).endswith("/1.21.4/0.16.10/1.0.1/server/jar")

            q_versions = await quilt.list_versions("1.21.4", stable_only=True)
            assert [v.version for v in q_versions] == ["0.27.1"]
            q_server = await quilt.get_artifact("1.21.4", "0.27.1", side=InstallSide.SERVER)
            assert q_server.artifact_kind == "installer_jar"
            assert q_server.filename == "quilt-installer-0.12.0.jar"


@pytest.mark.asyncio
async def test_neoforge_and_forge_loader_providers() -> None:
    nf_payload = b"PK\x03\x04neoforge-installer"
    nf_sha512 = hashlib.sha512(nf_payload).hexdigest()
    nf_sha1 = hashlib.sha1(nf_payload).hexdigest()
    forge_sha1 = "f" * 40

    with respx.mock() as router:
        router.get(f"{NEOFORGE_MAVEN_BASE}/api/maven/versions/releases/net/neoforged/neoforge").mock(
            return_value=httpx.Response(
                200,
                json={
                    "versions": [
                        "21.1.90",
                        "21.4.80-beta",
                        "21.4.100",
                        "21.4.115",
                    ]
                },
            )
        )
        nf_base = (
            f"{NEOFORGE_MAVEN_BASE}/releases/net/neoforged/neoforge/"
            "21.4.115/neoforge-21.4.115-installer.jar"
        )
        router.get(f"{nf_base}.sha512").mock(return_value=httpx.Response(200, text=nf_sha512))
        router.get(f"{nf_base}.sha1").mock(return_value=httpx.Response(200, text=nf_sha1))

        router.get(FORGE_PROMOTIONS_URL).mock(
            return_value=httpx.Response(
                200,
                json={"promos": {"1.21.4-recommended": "54.0.10", "1.21.4-latest": "54.0.20"}},
            )
        )
        router.get(f"{FORGE_MAVEN_BASE}/maven-metadata.xml").mock(
            return_value=httpx.Response(
                200,
                text=(
                    "<metadata><versioning><versions>"
                    "<version>1.21.4-54.0.10</version>"
                    "<version>1.21.4-54.0.20</version>"
                    "<version>1.20.1-47.3.0</version>"
                    "</versions></versioning></metadata>"
                ),
            )
        )
        router.get(
            f"{FORGE_MAVEN_BASE}/1.21.4-54.0.10/forge-1.21.4-54.0.10-installer.jar.sha1"
        ).mock(return_value=httpx.Response(200, text=forge_sha1))

        async with NeoForgeLoaderProvider() as neoforge, ForgeLoaderProvider() as forge:
            nf_versions = await neoforge.list_versions("1.21.4", stable_only=True)
            assert [v.version for v in nf_versions] == ["21.4.115", "21.4.100"]
            assert nf_versions[0].recommended is True

            nf_art = await neoforge.get_artifact("1.21.4", "21.4.115", side=InstallSide.CLIENT)
            assert nf_art.hashes.sha512 == nf_sha512
            assert nf_art.hashes.sha1 == nf_sha1
            assert nf_art.profile_id == "neoforge-21.4.115"

            forge_resolved = await forge.resolve_version("1.21.4")
            assert forge_resolved.version == "54.0.10"
            assert forge_resolved.recommended is True

            forge_art = await forge.get_artifact("1.21.4", "54.0.10", side=InstallSide.CLIENT)
            assert forge_art.hashes.sha1 == forge_sha1
            assert forge_art.profile_id == "1.21.4-forge-54.0.10"


class _StubClientBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[ModLoader, str, str]] = []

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
        self.calls.append((loader, mc_version, loader_version))
        profile_id = default_profile_id(loader, mc_version, loader_version)
        version_dir = runtime_dir / "versions" / profile_id
        version_dir.mkdir(parents=True, exist_ok=True)
        (version_dir / f"{profile_id}.json").write_text("{}", encoding="utf-8")
        on_max(1)
        on_status("Installed stub profile")
        on_progress(1)
        return profile_id


@pytest.mark.asyncio
async def test_loader_installer_client_idempotent_and_server_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = BlobCache(tmp_path / "cache")
    runtime_dir = tmp_path / "runtime"
    server_dir = tmp_path / "server"
    backend = _StubClientBackend()

    fab_server_bytes = b"PK\x03\x04fabric-server-launcher"
    nf_installer_bytes = b"PK\x03\x04neoforge-installer-bytes"
    nf_sha512 = hashlib.sha512(nf_installer_bytes).hexdigest()

    with respx.mock() as router:
        router.get(f"{FABRIC_META_BASE}/versions/installer").mock(
            return_value=httpx.Response(200, json=[{"version": "1.0.1", "stable": True}])
        )
        fab_srv_route = router.get(
            f"{FABRIC_META_BASE}/versions/loader/1.21.4/0.16.10/1.0.1/server/jar"
        ).mock(return_value=httpx.Response(200, content=fab_server_bytes))

        nf_url = (
            f"{NEOFORGE_MAVEN_BASE}/releases/net/neoforged/neoforge/"
            "21.4.115/neoforge-21.4.115-installer.jar"
        )
        router.get(f"{nf_url}.sha512").mock(return_value=httpx.Response(200, text=nf_sha512))
        router.get(f"{nf_url}.sha1").mock(return_value=httpx.Response(404))
        router.get(nf_url).mock(return_value=httpx.Response(200, content=nf_installer_bytes))

        bad_url = "https://bad.example.com/corrupt-installer.jar"
        router.get(bad_url).mock(return_value=httpx.Response(200, content=b"tampered"))

        async with (
            FabricLoaderProvider() as fabric,
            NeoForgeLoaderProvider() as neoforge,
            LoaderInstaller(cache=cache, client_backend=backend) as installer,
        ):
            # 1. Client install + idempotent second call
            client_art = await fabric.get_artifact("1.21.4", "0.16.10", side=InstallSide.CLIENT)
            res1 = await installer.install(client_art, runtime_dir=runtime_dir)
            assert res1.already_installed is False
            assert res1.profile_id == "fabric-loader-0.16.10-1.21.4"
            assert len(backend.calls) == 1

            res2 = await installer.install(client_art, runtime_dir=runtime_dir)
            assert res2.already_installed is True
            assert len(backend.calls) == 1

            # 2. Fabric server install (no Java required) + idempotent second call
            srv_art = await fabric.get_artifact("1.21.4", "0.16.10", side=InstallSide.SERVER)
            srv_res1 = await installer.install(srv_art, server_dir=server_dir)
            assert srv_res1.already_installed is False
            assert srv_res1.artifact_path is not None
            assert srv_res1.artifact_path.read_bytes() == fab_server_bytes

            srv_res2 = await installer.install(srv_art, server_dir=server_dir)
            assert srv_res2.already_installed is True
            assert fab_srv_route.call_count == 1

            # 3. NeoForge server install with missing Java downloads verified jar then raises
            monkeypatch.delenv("JAVA_HOME", raising=False)
            monkeypatch.setattr("shutil.which", lambda _name: None)
            nf_srv_art = await neoforge.get_artifact("1.21.4", "21.4.115", side=InstallSide.SERVER)
            nf_dir = tmp_path / "nf-server"
            with pytest.raises(JavaNotFoundError, match="--mods-only"):
                await installer.install(nf_srv_art, server_dir=nf_dir)
            assert (nf_dir / nf_srv_art.filename).read_bytes() == nf_installer_bytes

            # 4. Tampered artifact raises HashMismatchError
            corrupt_art = nf_srv_art.model_copy(
                update={"url": bad_url, "hashes": FileHashes(sha512="0" * 128)}
            )
            with pytest.raises(HashMismatchError):
                await installer.download_artifact(corrupt_art, tmp_path / "bad-out")


class _SingleModSource(PackageSource):
    def __init__(self, project: PackageProject, release: PackageRelease) -> None:
        self._project = project
        self._release = release

    @property
    def source_type(self) -> SourceType:
        return SourceType.MODRINTH

    @property
    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(search=False, hash_lookup=False)

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        if project_id_or_slug in (self._project.ref.project_id, self._project.slug):
            return self._project
        raise PackageNotFoundError(project_id_or_slug, source=SourceType.MODRINTH)

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        return [self._release]

    async def get_release(self, project_id_or_slug: str, version_id: str) -> PackageRelease:
        return self._release


@pytest.mark.asyncio
async def test_solver_resolves_and_validates_loader_constraints_from_jar() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            json.dumps(
                {
                    "id": "modern-mod",
                    "version": "1.0.0",
                    "depends": {"fabricloader": ">=0.16.5"},
                }
            ),
        )
    jar_bytes = buf.getvalue()

    project = PackageProject(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="MOD1", slug="modern-mod"),
        slug="modern-mod",
        name="Modern Mod",
    )
    release = PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id="MOD1", version_id="v1"),
        version_number="1.0.0",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="modern-mod-1.0.0.jar",
                url="https://cdn.test/modern-mod-1.0.0.jar",
                size=len(jar_bytes),
                hashes=FileHashes(sha512=hashlib.sha512(jar_bytes).hexdigest()),
            )
        ],
        published_at=datetime(2025, 1, 10, tzinfo=UTC),
    )

    with respx.mock() as router:
        router.get("https://cdn.test/modern-mod-1.0.0.jar").mock(
            return_value=httpx.Response(200, content=jar_bytes)
        )
        router.get(f"{FABRIC_META_BASE}/versions/loader/1.21.4").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"loader": {"version": "0.16.10", "stable": True}},
                    {"loader": {"version": "0.15.11", "stable": True}},
                ],
            )
        )

        async with (
            SourceRegistry([_SingleModSource(project, release)]) as src_reg,
            LoaderRegistry([FabricLoaderProvider()]) as loader_reg,
            JarInspector() as inspector,
        ):
            manifest_auto = ModManifest(
                instance=InstanceConfig(
                    name="pack", minecraft_version="1.21.4", loader=ModLoader.FABRIC
                ),
                mods={"modern-mod": ModEntry(source=SourceType.MODRINTH, slug="modern-mod")},
            )
            res = await DependencyResolver(
                src_reg,
                inspector=inspector,
                inspect_mode="always",
                loader_registry=loader_reg,
            ).resolve(manifest_auto)
            assert res.lockfile.loader_version == "0.16.10"
            assert res.lockfile.loader_artifact is not None
            assert res.lockfile.loader_artifact.profile_id == "fabric-loader-0.16.10-1.21.4"

            manifest_bad_pin = ModManifest(
                instance=InstanceConfig(
                    name="pack",
                    minecraft_version="1.21.4",
                    loader=ModLoader.FABRIC,
                    loader_version="0.15.11",
                ),
                mods={"modern-mod": ModEntry(source=SourceType.MODRINTH, slug="modern-mod")},
            )
            with pytest.raises(ResolutionError, match="does not satisfy"):
                await DependencyResolver(
                    src_reg,
                    inspector=inspector,
                    inspect_mode="always",
                    loader_registry=loader_reg,
                ).resolve(manifest_bad_pin)
