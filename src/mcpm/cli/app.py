"""Typer + Rich CLI entrypoint consuming ``mcpm.core``."""

from __future__ import annotations

import asyncio
import os
import shlex
import webbrowser
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from mcpm.cli.events import RichEventSink
from mcpm.core.dedup import deduplicate_search_results
from mcpm.core.downloader import BlobCache, DownloadManager, InstallSummary
from mcpm.core.exceptions import LockfileError, McpmError
from mcpm.core.inspector import JarInspector, JarMetadata
from mcpm.core.launcher import AuthManager, GameLauncher, LaunchConfig, redact_launch_command
from mcpm.core.loaders import (
    LoaderArtifact,
    LoaderInstaller,
    LoaderRegistry,
    create_default_loader_registry,
)
from mcpm.core.models import (
    InstallSide,
    InstanceConfig,
    LockedLoader,
    LockedPackage,
    Lockfile,
    ModEntry,
    ModLoader,
    ModManifest,
    ProviderRef,
    SearchQuery,
    SourceType,
)
from mcpm.core.solver import DependencyResolver, InspectMode
from mcpm.core.sources import (
    CurseForgeSource,
    DirectUrlSource,
    GitHubReleasesSource,
    ModrinthSource,
    PackageSource,
    SourceRegistry,
)
from mcpm.core.storage import (
    DEFAULT_LOCKFILE_NAME,
    DEFAULT_MANIFEST_NAME,
    compute_manifest_hash,
    load_lockfile,
    load_manifest,
    save_lockfile,
    save_manifest,
    upsert_mod_in_manifest,
)

app = typer.Typer(
    name="mcpm",
    help="Modern cross-platform Minecraft Mod Package Manager & Launcher.",
    no_args_is_help=True,
)
loader_app = typer.Typer(
    name="loader",
    help="Discover, download, and install Minecraft mod loaders (Fabric, NeoForge, Forge, Quilt).",
    no_args_is_help=True,
)
auth_app = typer.Typer(
    name="auth",
    help="Manage Minecraft Microsoft OAuth or offline player accounts.",
    no_args_is_help=True,
)
app.add_typer(loader_app, name="loader")
app.add_typer(auth_app, name="auth")

console = Console()
err_console = Console(stderr=True)


class InspectOption(StrEnum):
    """CLI choice for fallback ``.jar`` metadata inspection during resolution."""

    AUTO = "auto"
    ALWAYS = "always"
    NEVER = "never"


def create_registry() -> SourceRegistry:
    """Build the default multi-source ``SourceRegistry`` (overridable in tests)."""
    sources: list[PackageSource] = [ModrinthSource()]
    if os.environ.get("CURSEFORGE_API_KEY"):
        sources.append(CurseForgeSource())
    sources.append(GitHubReleasesSource())
    sources.append(DirectUrlSource())
    return SourceRegistry(sources)


def create_download_manager(
    *,
    cache_dir: Path | None = None,
    event_sink: RichEventSink | None = None,
) -> DownloadManager:
    """Build the default ``DownloadManager`` (overridable in tests)."""
    cache = BlobCache(cache_dir) if cache_dir is not None else BlobCache()
    return DownloadManager(cache=cache, event_sink=event_sink)


def create_inspector(
    *,
    cache_dir: Path | None = None,
    event_sink: RichEventSink | None = None,
) -> JarInspector:
    """Build the default ``JarInspector`` (overridable in tests)."""
    cache = BlobCache(cache_dir) if cache_dir is not None else BlobCache()
    return JarInspector(cache=cache, event_sink=event_sink)


def create_loader_registry() -> LoaderRegistry:
    """Build the default ``LoaderRegistry`` (overridable in tests)."""
    return create_default_loader_registry()


def create_loader_installer(
    *,
    cache_dir: Path | None = None,
    event_sink: RichEventSink | None = None,
) -> LoaderInstaller:
    """Build the default ``LoaderInstaller`` (overridable in tests)."""
    cache = BlobCache(cache_dir) if cache_dir is not None else BlobCache()
    return LoaderInstaller(cache=cache, event_sink=event_sink)


def create_auth_manager() -> AuthManager:
    """Build the default ``AuthManager`` (overridable in tests)."""
    return AuthManager()


def create_game_launcher(*, event_sink: RichEventSink | None = None) -> GameLauncher:
    """Build the default ``GameLauncher`` (overridable in tests)."""
    return GameLauncher(event_sink=event_sink)


def _manifest_path(project_dir: Path) -> Path:
    return project_dir / DEFAULT_MANIFEST_NAME


def _lockfile_path(project_dir: Path) -> Path:
    return project_dir / DEFAULT_LOCKFILE_NAME


@app.command()
def init(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory to initialize modlist.toml in."),
    ] = Path("."),
    name: Annotated[
        str | None,
        typer.Option("--name", "-n", help="Instance/modpack name (defaults to folder name)."),
    ] = None,
    mc: Annotated[
        str,
        typer.Option("--mc", "-m", help="Target Minecraft version (e.g. 1.21.4)."),
    ] = "1.21.4",
    loader: Annotated[
        ModLoader,
        typer.Option("--loader", "-l", help="Mod loader (fabric, neoforge, forge, quilt)."),
    ] = ModLoader.FABRIC,
    loader_version: Annotated[
        str | None,
        typer.Option("--loader-version", help="Optional pinned loader version."),
    ] = None,
    side: Annotated[
        InstallSide,
        typer.Option("--side", help="Target side (client, server, both)."),
    ] = InstallSide.CLIENT,
    manage_loader: Annotated[
        bool,
        typer.Option(
            "--manage-loader/--no-manage-loader",
            help="Manage and install the mod loader alongside mods.",
        ),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite an existing modlist.toml."),
    ] = False,
) -> None:
    """Initialize a new declarative ``modlist.toml`` in the project directory."""
    resolved_dir = project_dir.resolve()
    manifest_file = _manifest_path(resolved_dir)
    if manifest_file.exists() and not force:
        err_console.print(
            f"[red]Error:[/red] {manifest_file} already exists. Use --force to overwrite."
        )
        raise typer.Exit(code=1)

    instance_name = name or resolved_dir.name or "minecraft-pack"
    manifest = ModManifest(
        instance=InstanceConfig(
            name=instance_name,
            minecraft_version=mc,
            loader=loader,
            loader_version=loader_version,
            side=side,
            manage_loader=manage_loader,
        )
    )
    save_manifest(manifest, manifest_file)
    console.print(
        f"[green]Initialized[/green] {manifest_file} "
        f"([bold]{instance_name}[/bold], MC {mc}, {loader.value}, {side.value})"
    )


@app.command()
def add(
    mods: Annotated[
        list[str],
        typer.Argument(help="Mod slug/ID or '<source>:<slug>[@version]' specs to add."),
    ],
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml."),
    ] = Path("."),
    version: Annotated[
        str,
        typer.Option("--version", "-v", help="Version constraint (e.g. '^0.6.0', '>=1.0.0')."),
    ] = "*",
    source: Annotated[
        SourceType | None,
        typer.Option("--source", "-s", help="Explicit source provider."),
    ] = None,
    side: Annotated[
        InstallSide | None,
        typer.Option("--side", help="Restrict this mod to client, server, or both."),
    ] = None,
    pinned: Annotated[
        bool,
        typer.Option("--pinned", help="Prevent future 'update' calls from upgrading this mod."),
    ] = False,
    no_lock: Annotated[
        bool,
        typer.Option("--no-lock", help="Only edit modlist.toml without resolving mods.lock."),
    ] = False,
    no_install: Annotated[
        bool,
        typer.Option("--no-install", help="Resolve and lock without downloading jars."),
    ] = False,
    mods_dir: Annotated[
        Path | None,
        typer.Option("--mods-dir", help="Target mods/ directory (defaults to <dir>/mods)."),
    ] = None,
    mods_only: Annotated[
        bool,
        typer.Option("--mods-only", help="Skip resolving/installing the mod loader."),
    ] = False,
    game_dir: Annotated[
        Path | None,
        typer.Option("--game-dir", help="Shared Minecraft client runtime directory."),
    ] = None,
    java: Annotated[
        Path | None,
        typer.Option("--java", help="Explicit path to Java executable (Forge/NeoForge/Quilt)."),
    ] = None,
    inspect: Annotated[
        InspectOption,
        typer.Option("--inspect", help="Fallback .jar inspection mode (auto, always, never)."),
    ] = InspectOption.AUTO,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Add one or more mods to ``modlist.toml``, resolve dependencies, and install."""
    try:
        asyncio.run(
            _add_async(
                mods=mods,
                project_dir=project_dir.resolve(),
                version=version,
                source=source,
                side=side,
                pinned=pinned,
                no_lock=no_lock,
                no_install=no_install,
                mods_dir=mods_dir,
                mods_only=mods_only,
                game_dir=game_dir,
                java=java,
                inspect_mode=inspect.value,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _add_async(
    *,
    mods: list[str],
    project_dir: Path,
    version: str,
    source: SourceType | None,
    side: InstallSide | None,
    pinned: bool,
    no_lock: bool,
    no_install: bool,
    mods_dir: Path | None,
    mods_only: bool,
    game_dir: Path | None,
    java: Path | None,
    inspect_mode: InspectMode,
    verbose: bool,
) -> None:
    manifest_file = _manifest_path(project_dir)
    lock_file = _lockfile_path(project_dir)
    manifest = load_manifest(manifest_file)
    sink = RichEventSink(console, verbose=verbose)

    async with create_registry() as registry:
        for spec in mods:
            parsed_source = source
            parsed_identifier = spec
            parsed_version = version

            if spec.startswith(("http://", "https://")):
                parsed_source = SourceType.DIRECT
                parsed_identifier = spec
            elif ":" in spec:
                ref = ProviderRef.parse(spec)
                parsed_source = ref.source
                parsed_identifier = ref.project_id
                if ref.version_id and parsed_version == "*":
                    parsed_version = ref.version_id

            project = await registry.resolve_project_with_fallback(
                parsed_identifier,
                preferred=parsed_source,
                priority=manifest.sources.order,
            )
            if project.ref.source is SourceType.DIRECT:
                entry = ModEntry(
                    source=SourceType.DIRECT,
                    url=project.project_url,
                    version=parsed_version,
                    side=side,
                    pinned=pinned,
                )
            else:
                entry = ModEntry(
                    source=project.ref.source,
                    id=project.ref.project_id,
                    slug=project.slug,
                    version=parsed_version,
                    side=side,
                    pinned=pinned,
                )
            manifest = upsert_mod_in_manifest(manifest_file, project.slug, entry)
            console.print(
                f"[green]+[/green] Added [bold]{project.name}[/bold] "
                f"({project.ref.source.value}:{project.slug}, version={parsed_version})"
            )

        if no_lock:
            return

        manage_loader = manifest.instance.manage_loader and not mods_only
        async with (
            create_inspector(event_sink=sink) as inspector,
            create_loader_registry() as loader_registry,
        ):
            resolver = DependencyResolver(
                registry,
                event_sink=sink,
                inspector=inspector,
                inspect_mode=inspect_mode,
                loader_registry=loader_registry if manage_loader else None,
            )
            resolution = await resolver.resolve(manifest)
        for warning in resolution.warnings:
            console.print(f"[yellow]Warning:[/yellow] {warning}")
        save_lockfile(resolution.lockfile, lock_file)
        console.print(
            f"[green]Locked[/green] {len(resolution.lockfile.packages)} packages -> {lock_file}"
        )

    if not no_install:
        if manifest.instance.manage_loader and not mods_only:
            await _ensure_loader_installed(
                lockfile=resolution.lockfile,
                side=manifest.instance.side,
                project_dir=project_dir,
                game_dir=game_dir,
                java=java,
                sink=sink,
            )
        target_mods_dir = (mods_dir or (project_dir / "mods")).resolve()
        async with create_download_manager(event_sink=sink) as downloader:
            summary = await downloader.install_lockfile(resolution.lockfile, target_mods_dir)
        _print_install_summary(summary)


@app.command()
def install(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml and mods.lock."),
    ] = Path("."),
    mods_dir: Annotated[
        Path | None,
        typer.Option("--mods-dir", help="Target mods/ directory (defaults to <dir>/mods)."),
    ] = None,
    side: Annotated[
        InstallSide | None,
        typer.Option("--side", help="Override install side (client, server, both)."),
    ] = None,
    frozen: Annotated[
        bool,
        typer.Option("--frozen", help="Fail if mods.lock is missing or out of date."),
    ] = False,
    resolve: Annotated[
        bool,
        typer.Option("--resolve", help="Force re-resolving mods.lock from modlist.toml."),
    ] = False,
    sync: Annotated[
        bool,
        typer.Option("--sync/--no-sync", help="Remove stale .jar files not in mods.lock."),
    ] = True,
    mods_only: Annotated[
        bool,
        typer.Option("--mods-only", help="Install mods only without installing the mod loader."),
    ] = False,
    game_dir: Annotated[
        Path | None,
        typer.Option("--game-dir", help="Shared Minecraft client runtime directory."),
    ] = None,
    java: Annotated[
        Path | None,
        typer.Option("--java", help="Explicit path to Java executable (Forge/NeoForge/Quilt)."),
    ] = None,
    inspect: Annotated[
        InspectOption,
        typer.Option("--inspect", help="Fallback .jar inspection mode (auto, always, never)."),
    ] = InspectOption.AUTO,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Install verified mods and mod loader from ``mods.lock`` (resolving first if needed)."""
    try:
        asyncio.run(
            _install_async(
                project_dir=project_dir.resolve(),
                mods_dir=mods_dir,
                side=side,
                frozen=frozen,
                force_resolve=resolve,
                sync=sync,
                mods_only=mods_only,
                game_dir=game_dir,
                java=java,
                inspect_mode=inspect.value,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _install_async(
    *,
    project_dir: Path,
    mods_dir: Path | None,
    side: InstallSide | None,
    frozen: bool,
    force_resolve: bool,
    sync: bool,
    mods_only: bool,
    game_dir: Path | None,
    java: Path | None,
    inspect_mode: InspectMode,
    verbose: bool,
) -> None:
    manifest_file = _manifest_path(project_dir)
    lock_file = _lockfile_path(project_dir)
    sink = RichEventSink(console, verbose=verbose)

    manifest = load_manifest(manifest_file)
    expected_hash = compute_manifest_hash(manifest)

    lockfile: Lockfile | None = None
    if lock_file.exists():
        lockfile = load_lockfile(lock_file)

    manage_loader = manifest.instance.manage_loader and not mods_only
    needs_resolve = force_resolve or lockfile is None or lockfile.manifest_hash != expected_hash
    if needs_resolve:
        if frozen:
            reason = (
                f"{lock_file} is missing"
                if lockfile is None
                else f"{lock_file} is out of sync with {manifest_file}"
            )
            raise LockfileError(f"Frozen install aborted: {reason}")

        async with (
            create_registry() as registry,
            create_inspector(event_sink=sink) as inspector,
            create_loader_registry() as loader_registry,
        ):
            resolver = DependencyResolver(
                registry,
                event_sink=sink,
                inspector=inspector,
                inspect_mode=inspect_mode,
                loader_registry=loader_registry if manage_loader else None,
            )
            resolution = await resolver.resolve(manifest, existing_lockfile=lockfile)
            for warning in resolution.warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")
            lockfile = resolution.lockfile
            save_lockfile(lockfile, lock_file)
            console.print(f"[green]Updated[/green] {lock_file}")

    assert lockfile is not None
    if manage_loader:
        await _ensure_loader_installed(
            lockfile=lockfile,
            side=side or lockfile.side,
            project_dir=project_dir,
            game_dir=game_dir,
            java=java,
            sink=sink,
        )

    target_mods_dir = (mods_dir or (project_dir / "mods")).resolve()
    async with create_download_manager(event_sink=sink) as downloader:
        summary = await downloader.install_lockfile(
            lockfile,
            target_mods_dir,
            side=side,
            sync=sync,
        )
    _print_install_summary(summary)


@app.command()
def update(
    mods: Annotated[
        list[str] | None,
        typer.Argument(help="Specific mod names to upgrade (omit to update all unpinned mods)."),
    ] = None,
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml."),
    ] = Path("."),
    mods_dir: Annotated[
        Path | None,
        typer.Option("--mods-dir", help="Target mods/ directory (defaults to <dir>/mods)."),
    ] = None,
    no_install: Annotated[
        bool,
        typer.Option("--no-install", help="Update mods.lock without downloading jars."),
    ] = False,
    sync: Annotated[
        bool,
        typer.Option("--sync/--no-sync", help="Remove stale .jar files not in mods.lock."),
    ] = True,
    mods_only: Annotated[
        bool,
        typer.Option("--mods-only", help="Skip resolving/installing the mod loader."),
    ] = False,
    game_dir: Annotated[
        Path | None,
        typer.Option("--game-dir", help="Shared Minecraft client runtime directory."),
    ] = None,
    java: Annotated[
        Path | None,
        typer.Option("--java", help="Explicit path to Java executable (Forge/NeoForge/Quilt)."),
    ] = None,
    inspect: Annotated[
        InspectOption,
        typer.Option("--inspect", help="Fallback .jar inspection mode (auto, always, never)."),
    ] = InspectOption.AUTO,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Re-resolve latest compatible versions within ``modlist.toml`` constraints."""
    try:
        asyncio.run(
            _update_async(
                mods=mods,
                project_dir=project_dir.resolve(),
                mods_dir=mods_dir,
                no_install=no_install,
                sync=sync,
                mods_only=mods_only,
                game_dir=game_dir,
                java=java,
                inspect_mode=inspect.value,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _update_async(
    *,
    mods: list[str] | None,
    project_dir: Path,
    mods_dir: Path | None,
    no_install: bool,
    sync: bool,
    mods_only: bool,
    game_dir: Path | None,
    java: Path | None,
    inspect_mode: InspectMode,
    verbose: bool,
) -> None:
    manifest_file = _manifest_path(project_dir)
    lock_file = _lockfile_path(project_dir)
    sink = RichEventSink(console, verbose=verbose)

    manifest = load_manifest(manifest_file)
    old_lock = load_lockfile(lock_file) if lock_file.exists() else None
    upgrade_targets = set(mods) if mods else None
    manage_loader = manifest.instance.manage_loader and not mods_only

    async with (
        create_registry() as registry,
        create_inspector(event_sink=sink) as inspector,
        create_loader_registry() as loader_registry,
    ):
        resolver = DependencyResolver(
            registry,
            event_sink=sink,
            inspector=inspector,
            inspect_mode=inspect_mode,
            loader_registry=loader_registry if manage_loader else None,
        )
        resolution = await resolver.resolve(
            manifest,
            existing_lockfile=old_lock,
            upgrade_mods=upgrade_targets,
        )
        for warning in resolution.warnings:
            console.print(f"[yellow]Warning:[/yellow] {warning}")

    new_lock = resolution.lockfile
    save_lockfile(new_lock, lock_file)
    _print_lock_diff(old_lock, new_lock)

    if not no_install:
        if manage_loader:
            await _ensure_loader_installed(
                lockfile=new_lock,
                side=manifest.instance.side,
                project_dir=project_dir,
                game_dir=game_dir,
                java=java,
                sink=sink,
            )
        target_mods_dir = (mods_dir or (project_dir / "mods")).resolve()
        async with create_download_manager(event_sink=sink) as downloader:
            summary = await downloader.install_lockfile(new_lock, target_mods_dir, sync=sync)
        _print_install_summary(summary)


@app.command()
def search(
    query: Annotated[str, typer.Argument(help="Search terms for finding mods.")],
    mc: Annotated[
        str | None,
        typer.Option("--mc", "-m", help="Filter by Minecraft version."),
    ] = None,
    loader: Annotated[
        ModLoader | None,
        typer.Option("--loader", "-l", help="Filter by mod loader."),
    ] = None,
    source: Annotated[
        SourceType | None,
        typer.Option("--source", "-s", help="Restrict search to a single provider."),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=50)] = 10,
    no_dedup: Annotated[
        bool,
        typer.Option("--no-dedup", help="Disable cross-platform search deduplication."),
    ] = False,
) -> None:
    """Search for mods across configured package sources."""
    try:
        asyncio.run(
            _search_async(
                query=query,
                mc=mc,
                loader=loader,
                source=source,
                limit=limit,
                dedup=not no_dedup,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _search_async(
    *,
    query: str,
    mc: str | None,
    loader: ModLoader | None,
    source: SourceType | None,
    limit: int,
    dedup: bool,
) -> None:
    search_query = SearchQuery(query=query, game_version=mc, loader=loader, limit=limit)
    async with create_registry() as registry:
        target_sources = [source] if source is not None else None
        results = await registry.search_all(search_query, sources=target_sources)

    hits = (
        deduplicate_search_results(results)
        if dedup
        else [hit for res in results for hit in res.hits]
    )

    table = Table(title=f"Search results for '{query}'")
    table.add_column("Sources", style="cyan")
    table.add_column("Slug", style="bold green")
    table.add_column("Name")
    table.add_column("Downloads", justify="right")
    table.add_column("Summary")

    for hit in hits[:limit]:
        downloads = f"{hit.downloads:,}" if hit.downloads is not None else "-"
        all_sources = [hit.ref.source.value, *(s.value for s in hit.external_ids)]
        table.add_row(
            ", ".join(all_sources),
            hit.slug,
            hit.name,
            downloads,
            hit.summary[:72] + ("…" if len(hit.summary) > 72 else ""),
        )

    if not hits:
        console.print("[yellow]No matching mods found.[/yellow]")
        return
    console.print(table)


@app.command(name="list")
def list_mods(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml."),
    ] = Path("."),
) -> None:
    """List declared mods and their resolved lockfile versions."""
    try:
        resolved_dir = project_dir.resolve()
        manifest = load_manifest(_manifest_path(resolved_dir))
        lock_file = _lockfile_path(resolved_dir)
        lockfile = load_lockfile(lock_file) if lock_file.exists() else None
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    locked_map = lockfile.by_name() if lockfile else {}
    table = Table(
        title=(
            f"{manifest.instance.name} — MC {manifest.instance.minecraft_version} "
            f"({manifest.instance.loader.value})"
        )
    )
    table.add_column("Mod", style="bold")
    table.add_column("Kind")
    table.add_column("Constraint")
    table.add_column("Locked Version", style="green")
    table.add_column("Source", style="cyan")

    for name in sorted(manifest.mods):
        entry = manifest.mods[name]
        locked = locked_map.get(name)
        source_display = (
            _format_locked_sources(locked)
            if locked
            else (entry.source.value if entry.source else "-")
        )
        table.add_row(
            name,
            "explicit" if entry.enabled else "disabled",
            entry.version,
            locked.version if locked else "[dim]unlocked[/dim]",
            source_display,
        )

    for name, locked in sorted(locked_map.items()):
        if not locked.explicit and name not in manifest.mods:
            table.add_row(
                name,
                "[dim]transitive[/dim]",
                "-",
                locked.version,
                _format_locked_sources(locked),
            )

    console.print(table)


@app.command()
def inspect(
    target: Annotated[
        str,
        typer.Argument(
            help="Local .jar path, remote HTTP(S) .jar URL, or '<source>:<slug>' coordinate."
        ),
    ],
    mc: Annotated[
        str | None,
        typer.Option("--mc", "-m", help="Minecraft version (when inspecting a provider slug)."),
    ] = None,
    loader: Annotated[
        ModLoader | None,
        typer.Option("--loader", "-l", help="Mod loader (when inspecting a provider slug)."),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Inspect a local or remote ``.jar`` to display loader manifests, deps, and Jar-in-Jar info."""
    try:
        asyncio.run(_inspect_async(target=target, mc=mc, loader=loader, verbose=verbose))
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _inspect_async(
    *,
    target: str,
    mc: str | None,
    loader: ModLoader | None,
    verbose: bool,
) -> None:
    sink = RichEventSink(console, verbose=verbose)
    local_path = Path(target)
    async with create_inspector(event_sink=sink) as inspector:
        if local_path.is_file():
            meta = await inspector.inspect_local(local_path)
            label = local_path.name
        elif target.startswith(("http://", "https://")):
            meta = await inspector.inspect_url(target)
            label = target
        else:
            async with create_registry() as registry:
                preferred: SourceType | None = None
                identifier = target
                if ":" in target:
                    ref = ProviderRef.parse(target)
                    preferred = ref.source
                    identifier = ref.project_id
                project = await registry.resolve_project_with_fallback(
                    identifier, preferred=preferred
                )
                source = registry.get(project.ref.source)
                releases = await source.get_releases(
                    project.ref.project_id,
                    game_version=mc,
                    loader=loader,
                )
                if not releases or releases[0].primary_file is None:
                    raise McpmError(f"No downloadable release found for {target!r}")
                primary = releases[0].primary_file
                meta = await inspector.inspect_url(
                    str(primary.url),
                    hashes=primary.hashes,
                    known_size=primary.size or None,
                )
                label = f"{project.name} ({releases[0].version_number})"

    _print_jar_metadata(label, meta)


def _print_jar_metadata(label: str, meta: JarMetadata) -> None:
    summary = Table(title=f"JAR Metadata: {label}")
    summary.add_column("Field", style="cyan")
    summary.add_column("Value")
    summary.add_row("Manifests", ", ".join(meta.raw_manifest_files) or "-")
    summary.add_row("Loader", meta.loader.value if meta.loader else "-")
    summary.add_row("Mod IDs", ", ".join(meta.mod_ids) or "-")
    if meta.provides:
        summary.add_row("Provides", ", ".join(meta.provides))
    summary.add_row("Version", meta.version or "-")
    if meta.minecraft_constraint:
        summary.add_row("Minecraft Constraint", meta.minecraft_constraint)
    if meta.loader_constraint:
        summary.add_row("Loader Constraint", meta.loader_constraint)
    summary.add_row(
        "Environment",
        f"client={meta.environment.client.value}, server={meta.environment.server.value}",
    )
    console.print(summary)

    if meta.dependencies:
        dep_table = Table(title="Declared Dependencies")
        dep_table.add_column("Mod ID", style="bold")
        dep_table.add_column("Kind")
        dep_table.add_column("Version Range", style="green")
        for dep in meta.dependencies:
            dep_table.add_row(
                dep.mod_id or "-",
                dep.kind.value,
                dep.version_range or "*",
            )
        console.print(dep_table)

    if meta.embedded_mods:
        emb_table = Table(title="Embedded Jar-in-Jar Libraries")
        emb_table.add_column("Mod ID", style="bold")
        emb_table.add_column("Version", style="green")
        emb_table.add_column("File")
        for emb in meta.embedded_mods:
            emb_table.add_row(emb.mod_id, emb.version or "-", emb.filename or "-")
        console.print(emb_table)


def _format_locked_sources(pkg: LockedPackage) -> str:
    alt_sources = sorted(
        {ref.source.value for ref in pkg.alternate_refs if ref.source is not pkg.source}
    )
    if not alt_sources:
        return pkg.source.value
    return f"{pkg.source.value} (+{', '.join(alt_sources)})"


async def _resolve_loader_for_command(
    *,
    mc_version: str,
    loader: ModLoader,
    loader_version: str | None,
    side: InstallSide,
) -> LoaderArtifact:
    async with create_loader_registry() as registry:
        provider = registry.get(loader)
        resolved = await provider.resolve_version(mc_version, pinned=loader_version)
        return await provider.get_artifact(mc_version, resolved.version, side=side)


async def _ensure_loader_installed(
    *,
    lockfile: Lockfile,
    side: InstallSide,
    project_dir: Path,
    game_dir: Path | None,
    java: Path | None,
    sink: RichEventSink,
    force: bool = False,
) -> None:
    artifact: LockedLoader | LoaderArtifact
    if lockfile.loader_artifact is not None and lockfile.loader_artifact.side is side:
        artifact = lockfile.loader_artifact
    else:
        artifact = await _resolve_loader_for_command(
            mc_version=lockfile.minecraft_version,
            loader=lockfile.loader,
            loader_version=lockfile.loader_version,
            side=side,
        )

    async with create_loader_installer(event_sink=sink) as installer:
        result = await installer.install(
            artifact,
            runtime_dir=game_dir,
            server_dir=project_dir,
            java_path=java,
            force=force,
        )

    status = "already installed" if result.already_installed else "installed"
    detail = result.profile_id or (
        result.artifact_path.name if result.artifact_path is not None else str(result.target_dir)
    )
    console.print(
        f"[bold]Loader:[/bold] {result.loader.value} {result.version} "
        f"({status} -> {detail})"
    )


@loader_app.command(name="list")
def loader_list(
    mc: Annotated[
        str | None,
        typer.Option("--mc", "-m", help="Minecraft version (defaults to modlist.toml if present)."),
    ] = None,
    loader: Annotated[
        ModLoader | None,
        typer.Option("--loader", "-l", help="Mod loader (defaults to modlist.toml if present)."),
    ] = None,
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml."),
    ] = Path("."),
    show_all: Annotated[
        bool,
        typer.Option("--all", help="Include unstable/beta loader releases."),
    ] = False,
    limit: Annotated[int, typer.Option("--limit", min=1, max=100)] = 20,
) -> None:
    """List available mod loader versions for a Minecraft version."""
    try:
        resolved_mc = mc
        resolved_loader = loader
        manifest_file = _manifest_path(project_dir.resolve())
        if (resolved_mc is None or resolved_loader is None) and manifest_file.exists():
            manifest = load_manifest(manifest_file)
            resolved_mc = resolved_mc or manifest.instance.minecraft_version
            resolved_loader = resolved_loader or manifest.instance.loader
        if resolved_mc is None or resolved_loader is None:
            raise McpmError(
                "Specify --mc and --loader, or run inside a directory containing modlist.toml."
            )
        asyncio.run(
            _loader_list_async(
                mc_version=resolved_mc,
                loader=resolved_loader,
                stable_only=not show_all,
                limit=limit,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _loader_list_async(
    *,
    mc_version: str,
    loader: ModLoader,
    stable_only: bool,
    limit: int,
) -> None:
    async with create_loader_registry() as registry:
        provider = registry.get(loader)
        versions = await provider.list_versions(mc_version, stable_only=stable_only)

    if not versions:
        console.print(
            f"[yellow]No {loader.value} versions found for Minecraft {mc_version}.[/yellow]"
        )
        return

    table = Table(title=f"{loader.value} versions for Minecraft {mc_version}")
    table.add_column("Version", style="bold green")
    table.add_column("Stable")
    table.add_column("Recommended", style="cyan")
    for ver in versions[:limit]:
        table.add_row(
            ver.version,
            "yes" if ver.stable else "no",
            "yes" if ver.recommended else "",
        )
    console.print(table)


@loader_app.command(name="download")
def loader_download(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml / mods.lock."),
    ] = Path("."),
    out_dir: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="Output directory for downloaded loader artifact."),
    ] = None,
    mc: Annotated[
        str | None,
        typer.Option("--mc", "-m", help="Override Minecraft version."),
    ] = None,
    loader: Annotated[
        ModLoader | None,
        typer.Option("--loader", "-l", help="Override mod loader."),
    ] = None,
    version: Annotated[
        str | None,
        typer.Option("--version", "-v", help="Explicit loader version to download."),
    ] = None,
    side: Annotated[
        InstallSide | None,
        typer.Option("--side", help="Artifact target side (client, server, both)."),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Download and verify the mod loader artifact/installer jar without executing Java."""
    try:
        asyncio.run(
            _loader_download_async(
                project_dir=project_dir.resolve(),
                out_dir=out_dir,
                mc=mc,
                loader=loader,
                version=version,
                side=side,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _loader_download_async(
    *,
    project_dir: Path,
    out_dir: Path | None,
    mc: str | None,
    loader: ModLoader | None,
    version: str | None,
    side: InstallSide | None,
    verbose: bool,
) -> None:
    sink = RichEventSink(console, verbose=verbose)
    target_dir = (out_dir or project_dir).resolve()
    artifact = await _resolve_artifact_from_context(
        project_dir=project_dir,
        mc=mc,
        loader=loader,
        version=version,
        side=side,
    )
    async with create_loader_installer(event_sink=sink) as installer:
        saved_path = await installer.download_artifact(artifact, target_dir)
    console.print(f"[green]Saved[/green] {saved_path}")


@loader_app.command(name="install")
def loader_install(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Directory containing modlist.toml / mods.lock."),
    ] = Path("."),
    game_dir: Annotated[
        Path | None,
        typer.Option("--game-dir", help="Shared Minecraft client runtime directory."),
    ] = None,
    mc: Annotated[
        str | None,
        typer.Option("--mc", "-m", help="Override Minecraft version."),
    ] = None,
    loader: Annotated[
        ModLoader | None,
        typer.Option("--loader", "-l", help="Override mod loader."),
    ] = None,
    version: Annotated[
        str | None,
        typer.Option("--version", "-v", help="Explicit loader version to install."),
    ] = None,
    side: Annotated[
        InstallSide | None,
        typer.Option("--side", help="Target side (client, server, both)."),
    ] = None,
    java: Annotated[
        Path | None,
        typer.Option("--java", help="Explicit path to Java executable."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Re-install even if already present."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Install or repair the mod loader runtime without touching ``mods/``."""
    try:
        asyncio.run(
            _loader_install_async(
                project_dir=project_dir.resolve(),
                game_dir=game_dir,
                mc=mc,
                loader=loader,
                version=version,
                side=side,
                java=java,
                force=force,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _loader_install_async(
    *,
    project_dir: Path,
    game_dir: Path | None,
    mc: str | None,
    loader: ModLoader | None,
    version: str | None,
    side: InstallSide | None,
    java: Path | None,
    force: bool,
    verbose: bool,
) -> None:
    sink = RichEventSink(console, verbose=verbose)
    artifact = await _resolve_artifact_from_context(
        project_dir=project_dir,
        mc=mc,
        loader=loader,
        version=version,
        side=side,
    )
    async with create_loader_installer(event_sink=sink) as installer:
        result = await installer.install(
            artifact,
            runtime_dir=game_dir,
            server_dir=project_dir,
            java_path=java,
            force=force,
        )
    status = "already installed" if result.already_installed else "installed"
    detail = result.profile_id or (
        result.artifact_path.name if result.artifact_path is not None else str(result.target_dir)
    )
    console.print(
        f"[green]Loader {status}:[/green] {result.loader.value} {result.version} ({detail})"
    )


async def _resolve_artifact_from_context(
    *,
    project_dir: Path,
    mc: str | None,
    loader: ModLoader | None,
    version: str | None,
    side: InstallSide | None,
) -> LockedLoader | LoaderArtifact:
    manifest_file = _manifest_path(project_dir)
    lock_file = _lockfile_path(project_dir)

    manifest = load_manifest(manifest_file) if manifest_file.exists() else None
    lockfile = load_lockfile(lock_file) if lock_file.exists() else None

    target_mc = mc or (manifest.instance.minecraft_version if manifest else None)
    target_loader = loader or (manifest.instance.loader if manifest else None)
    target_side = side or (manifest.instance.side if manifest else InstallSide.CLIENT)
    target_version = (
        version
        or (lockfile.loader_version if lockfile else None)
        or (manifest.instance.loader_version if manifest else None)
    )

    if (
        lockfile is not None
        and lockfile.loader_artifact is not None
        and mc is None
        and loader is None
        and version is None
        and lockfile.loader_artifact.side is target_side
    ):
        return lockfile.loader_artifact

    if target_mc is None or target_loader is None:
        raise McpmError(
            "Specify --mc and --loader, or run inside a directory containing modlist.toml."
        )

    return await _resolve_loader_for_command(
        mc_version=target_mc,
        loader=target_loader,
        loader_version=target_version,
        side=target_side,
    )


@auth_app.command(name="login")
def auth_login(
    offline: Annotated[
        str | None,
        typer.Option(
            "--offline",
            metavar="PLAYER_NAME",
            help=(
                "Save an offline/dev profile using an in-game Minecraft player name "
                "(e.g. 'Steve', NOT your Microsoft email; singleplayer / offline servers only)."
            ),
        ),
    ] = None,
    client_id: Annotated[
        str | None,
        typer.Option(
            "--client-id",
            help="Azure App client ID for browser Microsoft OAuth (or set MCPM_MS_CLIENT_ID).",
        ),
    ] = None,
    redirect_uri: Annotated[
        str | None,
        typer.Option("--redirect-uri", help="OAuth redirect URI (or set MCPM_MS_REDIRECT_URI)."),
    ] = None,
    callback: Annotated[
        str | None,
        typer.Option(
            "--callback",
            help="Redirect callback URL or authorization code (non-interactive mode).",
        ),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option("--no-browser", help="Print the login URL without opening a browser."),
    ] = False,
) -> None:
    """Sign in via browser Microsoft OAuth (fetches your Minecraft Java profile automatically),
    or save an offline in-game player profile with ``--offline``.
    """
    try:
        asyncio.run(
            _auth_login_async(
                offline=offline,
                client_id=client_id,
                redirect_uri=redirect_uri,
                callback=callback,
                no_browser=no_browser,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


async def _auth_login_async(
    *,
    offline: str | None,
    client_id: str | None,
    redirect_uri: str | None,
    callback: str | None,
    no_browser: bool,
) -> None:
    manager = create_auth_manager()
    if offline is not None:
        profile = manager.save_offline_account(offline)
        console.print(
            f"[green]Saved offline profile:[/green] [bold]{profile.username}[/bold] "
            f"(UUID: {profile.uuid})"
        )
        return

    session = manager.start_microsoft_login(client_id=client_id, redirect_uri=redirect_uri)
    console.print("[cyan]Open this URL to sign in with Microsoft:[/cyan]")
    console.print(session.login_url)
    if not no_browser and callback is None:
        webbrowser.open(session.login_url)

    response_input = (
        callback
        if callback is not None
        else typer.prompt("Paste the redirect URL (or authorization code)")
    )
    profile = await manager.complete_microsoft_login(session, response_input)
    console.print(
        f"[green]Signed in as[/green] [bold]{profile.username}[/bold] "
        f"(UUID: {profile.uuid}, storage: {profile.token_storage})"
    )


@auth_app.command(name="status")
def auth_status() -> None:
    """Show the currently signed-in Minecraft account."""
    try:
        profile = create_auth_manager().get_active_account()
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if profile is None:
        console.print(
            "[yellow]Not signed in.[/yellow] "
            "Run 'mcpm auth login' (Microsoft browser OAuth) or "
            "'mcpm launch --offline <player_name>'."
        )
        return

    token_state = (
        "offline"
        if profile.account_type == "offline"
        else ("expired (will auto-refresh)" if profile.is_expired() else "valid")
    )
    table = Table(title="Active Minecraft Account")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Username", profile.username)
    table.add_row("UUID", profile.uuid)
    table.add_row("Type", profile.account_type)
    table.add_row("Token Storage", profile.token_storage)
    table.add_row("Token Status", token_state)
    console.print(table)


@auth_app.command(name="logout")
def auth_logout() -> None:
    """Remove stored Minecraft credentials from disk."""
    removed = create_auth_manager().logout()
    if removed:
        console.print("[green]Signed out and cleared stored credentials.[/green]")
    else:
        console.print("[yellow]No stored credentials found.[/yellow]")


@app.command()
def launch(
    project_dir: Annotated[
        Path,
        typer.Option("--dir", "-d", help="Instance directory containing modlist.toml / mods.lock."),
    ] = Path("."),
    game_dir: Annotated[
        Path | None,
        typer.Option("--game-dir", help="Shared Minecraft client runtime directory."),
    ] = None,
    mods_dir: Annotated[
        Path | None,
        typer.Option("--mods-dir", help="Target mods/ directory (defaults to <dir>/mods)."),
    ] = None,
    side: Annotated[
        InstallSide | None,
        typer.Option("--side", help="Launch as client or dedicated server (defaults to manifest)."),
    ] = None,
    offline: Annotated[
        str | None,
        typer.Option(
            "--offline",
            metavar="PLAYER_NAME",
            help=(
                "One-shot offline in-game Minecraft player name (e.g. 'Steve', "
                "NOT a Microsoft email; singleplayer / offline servers only)."
            ),
        ),
    ] = None,
    java: Annotated[
        Path | None,
        typer.Option("--java", help="Explicit path to Java executable."),
    ] = None,
    ram: Annotated[
        int | None,
        typer.Option("--ram", min=256, help="Maximum JVM heap size in MB (-Xmx<mb>M)."),
    ] = None,
    min_ram: Annotated[
        int | None,
        typer.Option("--min-ram", min=128, help="Initial JVM heap size in MB (-Xms<mb>M)."),
    ] = None,
    jvm_arg: Annotated[
        list[str] | None,
        typer.Option("--jvm-arg", help="Extra JVM argument (repeatable)."),
    ] = None,
    server_address: Annotated[
        str | None,
        typer.Option("--server-address", help="Auto-join multiplayer server (host[:port])."),
    ] = None,
    world: Annotated[
        str | None,
        typer.Option("--world", help="Auto-load singleplayer world name (Quick Play)."),
    ] = None,
    nogui: Annotated[
        bool,
        typer.Option("--nogui/--gui", help="Pass 'nogui' when launching a dedicated server."),
    ] = True,
    skip_install: Annotated[
        bool,
        typer.Option("--skip-install", help="Launch immediately without syncing loader/mods."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the resolved launch command without starting Java."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Sync loader + mods (unless ``--skip-install``) and launch Minecraft headlessly."""
    try:
        exit_code = asyncio.run(
            _launch_async(
                project_dir=project_dir.resolve(),
                game_dir=game_dir,
                mods_dir=mods_dir,
                side=side,
                offline=offline,
                java=java,
                max_ram_mb=ram,
                min_ram_mb=min_ram,
                extra_jvm_args=jvm_arg or [],
                server_address=server_address,
                world=world,
                nogui=nogui,
                skip_install=skip_install,
                dry_run=dry_run,
                verbose=verbose,
            )
        )
    except McpmError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if exit_code != 0:
        raise typer.Exit(code=exit_code)


async def _launch_async(
    *,
    project_dir: Path,
    game_dir: Path | None,
    mods_dir: Path | None,
    side: InstallSide | None,
    offline: str | None,
    java: Path | None,
    max_ram_mb: int | None,
    min_ram_mb: int | None,
    extra_jvm_args: list[str],
    server_address: str | None,
    world: str | None,
    nogui: bool,
    skip_install: bool,
    dry_run: bool,
    verbose: bool,
) -> int:
    sink = RichEventSink(console, verbose=verbose)
    lock_file = _lockfile_path(project_dir)

    if not skip_install:
        await _install_async(
            project_dir=project_dir,
            mods_dir=mods_dir,
            side=side,
            frozen=False,
            force_resolve=False,
            sync=True,
            mods_only=False,
            game_dir=game_dir,
            java=java,
            inspect_mode="auto",
            verbose=verbose,
        )

    if not lock_file.exists():
        raise LockfileError(
            f"Lockfile {lock_file} not found. Run 'mcpm install' first or omit '--skip-install'."
        )

    lockfile = load_lockfile(lock_file)
    target_side = side or lockfile.side
    config = LaunchConfig(
        instance_dir=project_dir,
        runtime_dir=game_dir,
        side=target_side,
        java_path=java,
        min_ram_mb=min_ram_mb,
        max_ram_mb=max_ram_mb,
        extra_jvm_args=extra_jvm_args,
        server_address=server_address,
        quick_play_singleplayer=world,
        nogui=nogui,
    )

    launcher = create_game_launcher(event_sink=sink)
    if target_side is InstallSide.SERVER:
        plan = launcher.prepare_server_launch(lockfile, config)
    else:
        auth_manager = create_auth_manager()
        account = await auth_manager.ensure_valid_account(offline_username=offline)
        plan = launcher.prepare_client_launch(lockfile, config, account)

    if dry_run:
        table = Table(title="Launch Plan (dry-run)")
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Side", plan.side.value)
        table.add_row("Working Dir", str(plan.working_dir))
        table.add_row("Java", str(plan.java_path))
        if plan.profile_id:
            table.add_row("Profile ID", plan.profile_id)
        if plan.account:
            table.add_row("Account", f"{plan.account.username} ({plan.account.account_type})")
        table.add_row("Command", shlex.join(redact_launch_command(plan.command)))
        console.print(table)
        return 0

    result = await launcher.launch(plan)
    return result.exit_code


def _print_install_summary(summary: InstallSummary) -> None:
    console.print(
        f"[bold]Done:[/bold] {len(summary.installed)} downloaded, "
        f"{len(summary.cached)} cached, {len(summary.removed)} removed"
        + (f", {len(summary.skipped)} skipped (side)" if summary.skipped else "")
    )


def _print_lock_diff(old_lock: Lockfile | None, new_lock: Lockfile) -> None:
    old_map = old_lock.by_name() if old_lock else {}
    new_map = new_lock.by_name()

    all_names = sorted(set(old_map) | set(new_map))
    changes: list[tuple[str, str, str, str]] = []
    for name in all_names:
        old_pkg = old_map.get(name)
        new_pkg = new_map.get(name)
        if old_pkg is None and new_pkg is not None:
            changes.append(("added", name, "-", new_pkg.version))
        elif old_pkg is not None and new_pkg is None:
            changes.append(("removed", name, old_pkg.version, "-"))
        elif (
            old_pkg is not None
            and new_pkg is not None
            and old_pkg.version_id != new_pkg.version_id
        ):
            changes.append(("updated", name, old_pkg.version, new_pkg.version))

    if not changes:
        console.print("[green]All packages are already up to date.[/green]")
        return

    table = Table(title="Lockfile Changes")
    table.add_column("Action")
    table.add_column("Package", style="bold")
    table.add_column("Previous")
    table.add_column("New", style="green")
    for action, name, old_ver, new_ver in changes:
        style = {"added": "green", "updated": "cyan", "removed": "red"}[action]
        table.add_row(f"[{style}]{action}[/{style}]", name, old_ver, new_ver)
    console.print(table)
