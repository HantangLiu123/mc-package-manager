"""Typer + Rich CLI entrypoint consuming ``mcpm.core``."""

from __future__ import annotations

import asyncio
import os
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
from mcpm.core.models import (
    InstallSide,
    InstanceConfig,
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

        async with create_inspector(event_sink=sink) as inspector:
            resolver = DependencyResolver(
                registry,
                event_sink=sink,
                inspector=inspector,
                inspect_mode=inspect_mode,
            )
            resolution = await resolver.resolve(manifest)
        for warning in resolution.warnings:
            console.print(f"[yellow]Warning:[/yellow] {warning}")
        save_lockfile(resolution.lockfile, lock_file)
        console.print(
            f"[green]Locked[/green] {len(resolution.lockfile.packages)} packages -> {lock_file}"
        )

    if not no_install:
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
    inspect: Annotated[
        InspectOption,
        typer.Option("--inspect", help="Fallback .jar inspection mode (auto, always, never)."),
    ] = InspectOption.AUTO,
    verbose: Annotated[bool, typer.Option("--verbose", help="Show detailed progress.")] = False,
) -> None:
    """Install verified mods from ``mods.lock`` (resolving first if needed)."""
    try:
        asyncio.run(
            _install_async(
                project_dir=project_dir.resolve(),
                mods_dir=mods_dir,
                side=side,
                frozen=frozen,
                force_resolve=resolve,
                sync=sync,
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
        ):
            resolver = DependencyResolver(
                registry,
                event_sink=sink,
                inspector=inspector,
                inspect_mode=inspect_mode,
            )
            resolution = await resolver.resolve(manifest, existing_lockfile=lockfile)
            for warning in resolution.warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")
            lockfile = resolution.lockfile
            save_lockfile(lockfile, lock_file)
            console.print(f"[green]Updated[/green] {lock_file}")

    assert lockfile is not None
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
    inspect_mode: InspectMode,
    verbose: bool,
) -> None:
    manifest_file = _manifest_path(project_dir)
    lock_file = _lockfile_path(project_dir)
    sink = RichEventSink(console, verbose=verbose)

    manifest = load_manifest(manifest_file)
    old_lock = load_lockfile(lock_file) if lock_file.exists() else None
    upgrade_targets = set(mods) if mods else None

    async with (
        create_registry() as registry,
        create_inspector(event_sink=sink) as inspector,
    ):
        resolver = DependencyResolver(
            registry,
            event_sink=sink,
            inspector=inspector,
            inspect_mode=inspect_mode,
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
