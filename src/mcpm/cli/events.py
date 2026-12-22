"""Rich console ``EventSink`` implementation for the CLI layer."""

from __future__ import annotations

from rich.console import Console

from mcpm.core.events import EventKind, ProgressEvent


class RichEventSink:
    """Renders ``mcpm.core`` progress events onto a Rich ``Console``."""

    def __init__(self, console: Console, *, verbose: bool = False) -> None:
        self._console = console
        self._verbose = verbose

    async def emit(self, event: ProgressEvent) -> None:
        if event.kind is EventKind.WARNING:
            self._console.print(f"[yellow]Warning:[/yellow] {event.message}")
        elif event.kind is EventKind.LAUNCH_OUTPUT:
            self._console.print(event.message, markup=False, highlight=False)
        elif event.kind is EventKind.LAUNCH_STARTED:
            self._console.print(f"[cyan]▶[/cyan] {event.message}")
        elif event.kind is EventKind.LAUNCH_EXITED:
            exit_code = event.data.get("exit_code", 0)
            badge = "[green]✓[/green]" if exit_code == 0 else "[red]✗[/red]"
            self._console.print(f"{badge} {event.message}")
        elif event.kind in (
            EventKind.RESOLVE_STARTED,
            EventKind.DOWNLOAD_STARTED,
            EventKind.LOADER_STARTED,
        ):
            self._console.print(f"[cyan]•[/cyan] {event.message}")
        elif event.kind in (
            EventKind.RESOLVE_FINISHED,
            EventKind.DOWNLOAD_FINISHED,
            EventKind.LOADER_FINISHED,
        ):
            self._console.print(f"[green]✓[/green] {event.message}")
        elif self._verbose and event.kind in (
            EventKind.RESOLVE_PACKAGE,
            EventKind.INSPECT_STARTED,
            EventKind.INSPECT_FINISHED,
            EventKind.LOADER_PROGRESS,
            EventKind.INFO,
        ):
            self._console.print(f"  [dim]{event.message}[/dim]")
