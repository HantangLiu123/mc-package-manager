"""Headless Minecraft client and dedicated server launcher service."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import minecraft_launcher_lib as mll
from minecraft_launcher_lib.types import MinecraftOptions
from pydantic import BaseModel, Field

from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.exceptions import LaunchError
from mcpm.core.launcher.auth import AccountProfile
from mcpm.core.loaders import default_profile_id, default_runtime_dir, find_java
from mcpm.core.models.common import InstallSide, ModLoader
from mcpm.core.models.lockfile import Lockfile


class LaunchConfig(BaseModel):
    """Runtime options for preparing and spawning a Minecraft client or server."""

    instance_dir: Path
    runtime_dir: Path | None = None
    side: InstallSide = InstallSide.CLIENT
    java_path: Path | None = None
    min_ram_mb: int | None = Field(default=None, ge=128)
    max_ram_mb: int | None = Field(default=None, ge=256)
    extra_jvm_args: list[str] = Field(default_factory=list)
    server_address: str | None = None
    quick_play_singleplayer: str | None = None
    nogui: bool = True
    launcher_name: str = "mcpm"
    launcher_version: str = "0.1.0"


class LaunchPlan(BaseModel):
    """Fully resolved command line and execution context ready to spawn."""

    command: list[str]
    working_dir: Path
    side: InstallSide
    java_path: Path
    profile_id: str | None = None
    account: AccountProfile | None = None


@dataclass
class LaunchResult:
    """Exit status and execution metadata returned after the game process terminates."""

    exit_code: int
    command: list[str]
    working_dir: Path


class CommandBuilderBackend(Protocol):
    """Pluggable client command builder (defaults to ``minecraft-launcher-lib``)."""

    def build_client_command(
        self,
        *,
        profile_id: str,
        runtime_dir: Path,
        options: MinecraftOptions,
    ) -> list[str]:
        """Build the JVM launch argv list for an installed client profile."""
        ...


class MinecraftLauncherLibCommandBackend:
    """Default ``CommandBuilderBackend`` powered by ``minecraft-launcher-lib``."""

    def build_client_command(
        self,
        *,
        profile_id: str,
        runtime_dir: Path,
        options: MinecraftOptions,
    ) -> list[str]:
        try:
            return mll.command.get_minecraft_command(profile_id, runtime_dir, options)
        except Exception as exc:
            raise LaunchError(
                f"Could not construct Minecraft launch command for {profile_id!r}: {exc}"
            ) from exc


class GameLauncher:
    """Prepares and spawns Minecraft client and dedicated server processes."""

    def __init__(
        self,
        *,
        command_backend: CommandBuilderBackend | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self._command_backend: CommandBuilderBackend = (
            command_backend or MinecraftLauncherLibCommandBackend()
        )
        self._events: EventSink = event_sink or NullEventSink()

    def prepare_client_launch(
        self,
        lockfile: Lockfile,
        config: LaunchConfig,
        account: AccountProfile,
    ) -> LaunchPlan:
        """Build a verified ``LaunchPlan`` for a Minecraft client instance."""
        runtime_dir = (config.runtime_dir or default_runtime_dir()).resolve()
        instance_dir = config.instance_dir.resolve()
        profile_id = _resolve_profile_id(lockfile)

        profile_json = runtime_dir / "versions" / profile_id / f"{profile_id}.json"
        if not profile_json.is_file():
            raise LaunchError(
                f"Client loader profile {profile_id!r} is not installed in {runtime_dir}. "
                "Run 'mcpm install' or 'mcpm loader install' first."
            )

        java = find_java(config.java_path)
        jvm_args = _build_jvm_args(config)

        options: MinecraftOptions = {
            "username": account.username,
            "uuid": account.uuid,
            "token": account.access_token,
            "executablePath": str(java),
            "gameDirectory": str(instance_dir),
            "launcherName": config.launcher_name,
            "launcherVersion": config.launcher_version,
        }
        if jvm_args:
            options["jvmArguments"] = jvm_args
        if config.server_address:
            options["quickPlayMultiplayer"] = config.server_address
        if config.quick_play_singleplayer:
            options["quickPlaySingleplayer"] = config.quick_play_singleplayer

        command = self._command_backend.build_client_command(
            profile_id=profile_id,
            runtime_dir=runtime_dir,
            options=options,
        )
        return LaunchPlan(
            command=command,
            working_dir=instance_dir,
            side=InstallSide.CLIENT,
            java_path=java,
            profile_id=profile_id,
            account=account,
        )

    def prepare_server_launch(
        self,
        lockfile: Lockfile,
        config: LaunchConfig,
    ) -> LaunchPlan:
        """Build a verified ``LaunchPlan`` for a dedicated modded Minecraft server."""
        server_dir = config.instance_dir.resolve()
        java = find_java(config.java_path)
        jvm_args = _build_jvm_args(config)
        server_args = ["nogui"] if config.nogui else []

        # 1. Modern Forge / NeoForge `@libraries/.../(win|unix)_args.txt`
        if lockfile.loader in (ModLoader.FORGE, ModLoader.NEOFORGE):
            args_file = _find_forge_args_file(server_dir, lockfile)
            if args_file is not None:
                rel_args = args_file.relative_to(server_dir).as_posix()
                command = [str(java), *jvm_args, f"@{rel_args}", *server_args]
                return LaunchPlan(
                    command=command,
                    working_dir=server_dir,
                    side=InstallSide.SERVER,
                    java_path=java,
                    profile_id=lockfile.loader_artifact.profile_id
                    if lockfile.loader_artifact
                    else None,
                )

        # 2. Direct runnable server JAR (Fabric server jar, Quilt server launch jar, legacy Forge)
        server_jar = _find_server_jar(server_dir, lockfile)
        if server_jar is not None:
            command = [str(java), *jvm_args, "-jar", str(server_jar), *server_args]
            return LaunchPlan(
                command=command,
                working_dir=server_dir,
                side=InstallSide.SERVER,
                java_path=java,
            )

        raise LaunchError(
            f"No installed {lockfile.loader.value} server launcher found in {server_dir}. "
            "Run 'mcpm install --side server' or 'mcpm loader install --side server' first."
        )

    async def launch(
        self,
        plan: LaunchPlan,
        *,
        stream_output: bool = True,
    ) -> LaunchResult:
        """Spawn the planned Minecraft process and stream output lines to ``EventSink``."""
        plan.working_dir.mkdir(parents=True, exist_ok=True)
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LAUNCH_STARTED,
                message=f"Launching Minecraft ({plan.side.value}) in {plan.working_dir}",
                data={"profile_id": plan.profile_id, "side": plan.side.value},
            )
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *plan.command,
                cwd=str(plan.working_dir),
                stdout=asyncio.subprocess.PIPE if stream_output else None,
                stderr=asyncio.subprocess.STDOUT if stream_output else None,
            )
        except OSError as exc:
            raise LaunchError(f"Failed to spawn Minecraft process: {exc}") from exc

        if stream_output and proc.stdout is not None:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                await self._events.emit(
                    ProgressEvent(
                        kind=EventKind.LAUNCH_OUTPUT,
                        message=line,
                    )
                )

        exit_code = await proc.wait()
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.LAUNCH_EXITED,
                message=f"Minecraft exited with code {exit_code}",
                data={"exit_code": exit_code},
            )
        )
        return LaunchResult(
            exit_code=exit_code,
            command=plan.command,
            working_dir=plan.working_dir,
        )


def redact_launch_command(command: Sequence[str]) -> list[str]:
    """Return a copy of ``command`` with sensitive tokens (e.g. ``--accessToken``) redacted."""
    redacted: list[str] = []
    hide_next = False
    for arg in command:
        if hide_next:
            redacted.append("<REDACTED>")
            hide_next = False
            continue
        if arg == "--accessToken":
            redacted.append(arg)
            hide_next = True
        elif arg.startswith("--accessToken="):
            redacted.append("--accessToken=<REDACTED>")
        else:
            redacted.append(arg)
    return redacted


def _resolve_profile_id(lockfile: Lockfile) -> str:
    if lockfile.loader_artifact is not None and lockfile.loader_artifact.profile_id:
        return lockfile.loader_artifact.profile_id
    if lockfile.loader_version:
        return default_profile_id(
            lockfile.loader, lockfile.minecraft_version, lockfile.loader_version
        )
    raise LaunchError(
        "Lockfile does not contain a resolved loader version. "
        "Run 'mcpm install' without '--mods-only' first."
    )


def _build_jvm_args(config: LaunchConfig) -> list[str]:
    args: list[str] = []
    if config.min_ram_mb is not None:
        args.append(f"-Xms{config.min_ram_mb}M")
    if config.max_ram_mb is not None:
        args.append(f"-Xmx{config.max_ram_mb}M")
    args.extend(config.extra_jvm_args)
    return args


def _find_forge_args_file(server_dir: Path, lockfile: Lockfile) -> Path | None:
    args_filename = "win_args.txt" if sys.platform == "win32" else "unix_args.txt"
    if lockfile.loader is ModLoader.NEOFORGE and lockfile.loader_version:
        exact = (
            server_dir
            / "libraries"
            / "net"
            / "neoforged"
            / "neoforge"
            / lockfile.loader_version
            / args_filename
        )
        if exact.is_file():
            return exact
    if lockfile.loader is ModLoader.FORGE and lockfile.loader_version:
        exact = (
            server_dir
            / "libraries"
            / "net"
            / "minecraftforge"
            / "forge"
            / f"{lockfile.minecraft_version}-{lockfile.loader_version}"
            / args_filename
        )
        if exact.is_file():
            return exact

    libs_dir = server_dir / "libraries"
    if libs_dir.is_dir():
        for match in sorted(libs_dir.rglob(args_filename)):
            if match.is_file():
                return match
    return None


def _find_server_jar(server_dir: Path, lockfile: Lockfile) -> Path | None:
    if (
        lockfile.loader_artifact is not None
        and lockfile.loader_artifact.artifact_kind == "server_jar"
    ):
        exact = server_dir / lockfile.loader_artifact.filename
        if exact.is_file():
            return exact

    patterns = {
        ModLoader.FABRIC: ("fabric-server-*.jar", "fabric-server-launch.jar"),
        ModLoader.QUILT: ("quilt-server-launch.jar", "quilt-server-*.jar"),
        ModLoader.FORGE: ("forge-*-universal.jar", "forge-*.jar"),
        ModLoader.NEOFORGE: ("neoforge-*.jar",),
    }
    for pattern in patterns.get(lockfile.loader, ()):
        for candidate in sorted(server_dir.glob(pattern)):
            if candidate.is_file() and not candidate.name.endswith("-installer.jar"):
                return candidate
    return None
