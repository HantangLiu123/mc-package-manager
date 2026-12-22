"""Mod loader downloader, shared client runtime installer, and server installer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

import httpx
import minecraft_launcher_lib as mll
from minecraft_launcher_lib.types import CallbackDict

from mcpm.core.downloader.cache import BlobCache, hash_file, verify_hashes
from mcpm.core.downloader.murmur2 import compute_curseforge_murmur2_file
from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.exceptions import HashMismatchError, JavaNotFoundError, LoaderError
from mcpm.core.loaders.base import LoaderArtifact
from mcpm.core.models.common import FileHashes, InstallSide, ModLoader
from mcpm.core.models.lockfile import LockedLoader
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

SERVER_MARKER_FILENAME = ".mcpm-loader.json"


def default_runtime_dir() -> Path:
    """Return the shared Minecraft client runtime directory (assets, libraries, versions)."""
    env_override = os.environ.get("MCPM_RUNTIME_DIR")
    if env_override:
        return Path(env_override).expanduser()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "mcpm" / "runtime"

    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "mcpm" / "runtime"

    return Path.home() / ".local" / "share" / "mcpm" / "runtime"


def find_java(explicit: Path | None = None) -> Path:
    """Locate a Java executable via explicit path, ``JAVA_HOME``, or ``PATH``."""
    if explicit is not None:
        resolved = explicit.expanduser().resolve()
        if resolved.is_file():
            return resolved
        raise JavaNotFoundError(f"Specified Java executable does not exist: {resolved}")

    java_home = os.environ.get("JAVA_HOME")
    exe_name = "java.exe" if sys.platform == "win32" else "java"
    if java_home:
        candidate = Path(java_home) / "bin" / exe_name
        if candidate.is_file():
            return candidate

    on_path = shutil.which("java")
    if on_path:
        return Path(on_path)

    raise JavaNotFoundError(
        "Java executable not found on PATH or JAVA_HOME. "
        "Install Java 21+, pass --java <path>, or re-run with --mods-only."
    )


def default_profile_id(loader: ModLoader, mc_version: str, loader_version: str) -> str:
    """Compute the standard Minecraft version profile ID for a mod loader."""
    if loader is ModLoader.FABRIC:
        return f"fabric-loader-{loader_version}-{mc_version}"
    if loader is ModLoader.QUILT:
        return f"quilt-loader-{loader_version}-{mc_version}"
    if loader is ModLoader.NEOFORGE:
        return f"neoforge-{loader_version}"
    return f"{mc_version}-forge-{loader_version}"


@dataclass
class LoaderInstallResult:
    """Summary returned by ``LoaderInstaller.install()``."""

    loader: ModLoader
    version: str
    minecraft_version: str
    side: InstallSide
    target_dir: Path
    profile_id: str | None = None
    artifact_path: Path | None = None
    already_installed: bool = False


class ClientInstallBackend(Protocol):
    """Pluggable client loader installation backend (defaults to ``minecraft-launcher-lib``)."""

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
        """Install vanilla + loader into ``runtime_dir`` and return the installed profile ID."""
        ...


class MinecraftLauncherLibBackend:
    """Default ``ClientInstallBackend`` delegating to ``minecraft-launcher-lib``."""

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
        mod_loader = mll.mod_loader.get_mod_loader(loader.value)
        callbacks: CallbackDict = {
            "setStatus": on_status,
            "setProgress": on_progress,
            "setMax": on_max,
        }
        try:
            installed_id = mod_loader.install(
                mc_version,
                runtime_dir,
                loader_version=loader_version,
                callback=callbacks,
                java=java,
            )
            return str(installed_id)
        except Exception as exc:
            raise LoaderError(
                f"Failed to install {loader.value} {loader_version} for Minecraft "
                f"{mc_version}: {exc}"
            ) from exc


class LoaderInstaller:
    """Downloads, verifies, caches, and installs mod loaders for client or server targets."""

    def __init__(
        self,
        *,
        cache: BlobCache | None = None,
        client: httpx.AsyncClient | None = None,
        client_backend: ClientInstallBackend | None = None,
        event_sink: EventSink | None = None,
        timeout: float = 120.0,
    ) -> None:
        self._cache = cache or BlobCache()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": DEFAULT_USER_AGENT},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )
        self._client_backend: ClientInstallBackend = (
            client_backend or MinecraftLauncherLibBackend()
        )
        self._events: EventSink = event_sink or NullEventSink()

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
        if self._owns_client:
            await self._client.aclose()

    def is_client_installed(
        self,
        artifact: LoaderArtifact | LockedLoader,
        runtime_dir: Path,
    ) -> bool:
        """Return True if the exact client loader version profile already exists."""
        profile_id = artifact.profile_id or default_profile_id(
            artifact.loader, artifact.minecraft_version, artifact.version
        )
        profile_json = runtime_dir / "versions" / profile_id / f"{profile_id}.json"
        return profile_json.is_file()

    def is_server_installed(
        self,
        artifact: LoaderArtifact | LockedLoader,
        server_dir: Path,
    ) -> bool:
        """Return True if the exact server loader version is already installed in ``server_dir``."""
        marker_path = server_dir / SERVER_MARKER_FILENAME
        if not marker_path.is_file():
            return False
        try:
            data = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if (
            data.get("loader") != artifact.loader.value
            or data.get("version") != artifact.version
            or data.get("minecraft_version") != artifact.minecraft_version
        ):
            return False
        if artifact.artifact_kind == "server_jar":
            return (server_dir / artifact.filename).is_file()
        return True

    async def download_artifact(
        self,
        artifact: LoaderArtifact | LockedLoader,
        out_dir: Path,
    ) -> Path:
        """Download and verify a loader artifact into ``out_dir``, reusing ``BlobCache``."""
        out_dir.mkdir(parents=True, exist_ok=True)
        self._cache.ensure_dirs()
        dest_path = out_dir / artifact.filename

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LOADER_STARTED,
                message=(
                    f"Downloading {artifact.loader.value} {artifact.version} "
                    f"({artifact.filename})"
                ),
            )
        )

        # 1. Reuse already-present verified file in out_dir.
        if dest_path.is_file() and artifact.hashes.best_hash() is not None:
            existing_hashes = await asyncio.to_thread(hash_file, dest_path)
            if existing_hashes.matches(artifact.hashes) is True:
                await self._events.emit(
                    ProgressEvent(
                        kind=EventKind.LOADER_FINISHED,
                        message=f"Verified existing loader artifact {artifact.filename}",
                    )
                )
                return dest_path

        # 2. Reuse verified BlobCache entry when hash is known.
        if artifact.hashes.best_hash() is not None:
            cached_blob = self._cache.lookup(artifact.hashes)
            if cached_blob is not None:
                blob_hashes = await asyncio.to_thread(hash_file, cached_blob)
                if blob_hashes.matches(artifact.hashes) is not False:
                    await asyncio.to_thread(self._cache.materialize, cached_blob, dest_path)
                    await self._events.emit(
                        ProgressEvent(
                            kind=EventKind.LOADER_FINISHED,
                            message=f"Linked loader artifact from cache: {artifact.filename}",
                        )
                    )
                    return dest_path
                cached_blob.unlink(missing_ok=True)

        # 3. Stream download + hash verification + store in BlobCache.
        temp_path = self._cache.tmp_dir / f"{uuid.uuid4().hex}-{artifact.filename}.part"
        try:
            actual_hashes = await self._stream_download(str(artifact.url), temp_path, artifact)
            verify_hashes(actual_hashes, artifact.hashes, filename=artifact.filename)
            blob_path = await asyncio.to_thread(self._cache.store, temp_path, actual_hashes)
            await asyncio.to_thread(self._cache.materialize, blob_path, dest_path)
        except HashMismatchError:
            temp_path.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError) as exc:
            temp_path.unlink(missing_ok=True)
            raise LoaderError(
                f"Failed to download {artifact.filename} from {artifact.url}: {exc}"
            ) from exc

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LOADER_FINISHED,
                message=f"Downloaded {artifact.filename}",
            )
        )
        return dest_path

    async def install(
        self,
        artifact: LoaderArtifact | LockedLoader,
        *,
        runtime_dir: Path | None = None,
        server_dir: Path | None = None,
        java_path: Path | None = None,
        force: bool = False,
    ) -> LoaderInstallResult:
        """Install the resolved mod loader for either client (shared runtime) or server."""
        if artifact.side is InstallSide.SERVER:
            return await self._install_server(
                artifact,
                server_dir=(server_dir or Path.cwd()).resolve(),
                java_path=java_path,
                force=force,
            )
        return await self._install_client(
            artifact,
            runtime_dir=(runtime_dir or default_runtime_dir()).resolve(),
            java_path=java_path,
            force=force,
        )

    async def _install_client(
        self,
        artifact: LoaderArtifact | LockedLoader,
        *,
        runtime_dir: Path,
        java_path: Path | None,
        force: bool,
    ) -> LoaderInstallResult:
        profile_id = artifact.profile_id or default_profile_id(
            artifact.loader, artifact.minecraft_version, artifact.version
        )
        if not force and self.is_client_installed(artifact, runtime_dir):
            await self._events.emit(
                ProgressEvent(
                    kind=EventKind.LOADER_FINISHED,
                    message=(
                        f"Loader {artifact.loader.value} {artifact.version} "
                        f"already installed ({profile_id})"
                    ),
                )
            )
            return LoaderInstallResult(
                loader=artifact.loader,
                version=artifact.version,
                minecraft_version=artifact.minecraft_version,
                side=artifact.side,
                target_dir=runtime_dir,
                profile_id=profile_id,
                already_installed=True,
            )

        resolved_java: Path | None = None
        if java_path is not None or artifact.loader in (ModLoader.FORGE, ModLoader.NEOFORGE):
            resolved_java = find_java(java_path)

        runtime_dir.mkdir(parents=True, exist_ok=True)
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LOADER_STARTED,
                message=(
                    f"Installing {artifact.loader.value} {artifact.version} for Minecraft "
                    f"{artifact.minecraft_version} into {runtime_dir}"
                ),
            )
        )

        loop = asyncio.get_running_loop()
        total_steps = 0
        status_text = ""

        def _schedule_emit(msg: str, current: int | None, total: int | None) -> None:
            loop.call_soon_threadsafe(
                asyncio.create_task,
                self._events.emit(
                    ProgressEvent(
                        kind=EventKind.LOADER_PROGRESS,
                        message=msg,
                        current=current,
                        total=total,
                    )
                ),
            )

        def _on_status(status: str) -> None:
            nonlocal status_text
            status_text = status
            _schedule_emit(status, None, None)

        def _on_max(max_val: int) -> None:
            nonlocal total_steps
            total_steps = max_val

        def _on_progress(val: int) -> None:
            total = total_steps or None
            status = status_text or f"Installing {artifact.loader.value}"
            _schedule_emit(status, val, total)

        installed_id = await asyncio.to_thread(
            self._client_backend.install_client_loader,
            loader=artifact.loader,
            mc_version=artifact.minecraft_version,
            loader_version=artifact.version,
            runtime_dir=runtime_dir,
            java=resolved_java,
            on_status=_on_status,
            on_progress=_on_progress,
            on_max=_on_max,
        )

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LOADER_FINISHED,
                message=f"Installed client loader {installed_id}",
            )
        )
        return LoaderInstallResult(
            loader=artifact.loader,
            version=artifact.version,
            minecraft_version=artifact.minecraft_version,
            side=artifact.side,
            target_dir=runtime_dir,
            profile_id=installed_id,
            already_installed=False,
        )

    async def _install_server(
        self,
        artifact: LoaderArtifact | LockedLoader,
        *,
        server_dir: Path,
        java_path: Path | None,
        force: bool,
    ) -> LoaderInstallResult:
        if not force and self.is_server_installed(artifact, server_dir):
            await self._events.emit(
                ProgressEvent(
                    kind=EventKind.LOADER_FINISHED,
                    message=(
                        f"Server loader {artifact.loader.value} {artifact.version} "
                        f"already installed in {server_dir}"
                    ),
                )
            )
            return LoaderInstallResult(
                loader=artifact.loader,
                version=artifact.version,
                minecraft_version=artifact.minecraft_version,
                side=InstallSide.SERVER,
                target_dir=server_dir,
                artifact_path=server_dir / artifact.filename,
                already_installed=True,
            )

        artifact_path = await self.download_artifact(artifact, server_dir)

        if artifact.artifact_kind == "installer_jar":
            try:
                java = find_java(java_path)
            except JavaNotFoundError as exc:
                raise JavaNotFoundError(
                    f"Downloaded installer to {artifact_path}, but Java is required to "
                    f"run the {artifact.loader.value} server installer. "
                    "Install Java 21+, pass --java <path>, or re-run with --mods-only."
                ) from exc

            cmd = _build_server_installer_cmd(java, artifact_path, artifact, server_dir)
            await self._events.emit(
                ProgressEvent(
                    kind=EventKind.LOADER_PROGRESS,
                    message=f"Running {artifact.loader.value} server installer...",
                )
            )
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(server_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                err_tail = stderr.decode("utf-8", errors="replace").strip()[-500:]
                raise LoaderError(
                    f"{artifact.loader.value} server installer exited with code "
                    f"{proc.returncode}: {err_tail}"
                )

        _write_server_marker(server_dir, artifact)
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LOADER_FINISHED,
                message=(
                    f"Installed server loader {artifact.loader.value} {artifact.version} "
                    f"in {server_dir}"
                ),
            )
        )
        return LoaderInstallResult(
            loader=artifact.loader,
            version=artifact.version,
            minecraft_version=artifact.minecraft_version,
            side=InstallSide.SERVER,
            target_dir=server_dir,
            artifact_path=artifact_path,
            already_installed=False,
        )

    async def _stream_download(
        self,
        url: str,
        temp_path: Path,
        artifact: LoaderArtifact | LockedLoader,
    ) -> FileHashes:
        h_sha512 = hashlib.sha512()
        h_sha256 = hashlib.sha256()
        h_sha1 = hashlib.sha1()
        downloaded = 0

        async with self._client.stream("GET", url) as response:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length") or 0)
            with temp_path.open("wb") as fh:
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    fh.write(chunk)
                    h_sha512.update(chunk)
                    h_sha256.update(chunk)
                    h_sha1.update(chunk)
                    downloaded += len(chunk)
                    await self._events.emit(
                        ProgressEvent(
                            kind=EventKind.LOADER_PROGRESS,
                            message=f"Downloading {artifact.filename}",
                            current=downloaded,
                            total=total or None,
                        )
                    )

        murmur2 = await asyncio.to_thread(compute_curseforge_murmur2_file, temp_path)
        return FileHashes(
            sha512=h_sha512.hexdigest(),
            sha256=h_sha256.hexdigest(),
            sha1=h_sha1.hexdigest(),
            murmur2=murmur2,
        )


def _build_server_installer_cmd(
    java: Path,
    installer_jar: Path,
    artifact: LoaderArtifact | LockedLoader,
    server_dir: Path,
) -> list[str]:
    if artifact.loader is ModLoader.QUILT:
        return [
            str(java),
            "-jar",
            str(installer_jar),
            "install",
            "server",
            artifact.minecraft_version,
            artifact.version,
            "--download-server",
            f"--install-dir={server_dir}",
        ]
    # Forge and NeoForge both support `--installServer` in the working directory.
    return [str(java), "-jar", str(installer_jar), "--installServer"]


def _write_server_marker(server_dir: Path, artifact: LoaderArtifact | LockedLoader) -> None:
    marker_path = server_dir / SERVER_MARKER_FILENAME
    payload = {
        "loader": artifact.loader.value,
        "version": artifact.version,
        "minecraft_version": artifact.minecraft_version,
        "filename": artifact.filename,
        "artifact_kind": artifact.artifact_kind,
    }
    marker_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
