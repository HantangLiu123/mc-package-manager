"""UI-agnostic progress and lifecycle event primitives.

Both the Typer/Rich CLI and the FastAPI WebSocket bridge implement ``EventSink``
to render live progress without coupling ``mcpm.core`` to any UI framework.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class EventKind(StrEnum):
    """High-level categories of core engine events."""

    RESOLVE_STARTED = "resolve.started"
    RESOLVE_PACKAGE = "resolve.package"
    RESOLVE_FINISHED = "resolve.finished"
    INSPECT_STARTED = "inspect.started"
    INSPECT_FINISHED = "inspect.finished"
    DOWNLOAD_STARTED = "download.started"
    DOWNLOAD_PROGRESS = "download.progress"
    DOWNLOAD_FINISHED = "download.finished"
    LOADER_STARTED = "loader.started"
    LOADER_PROGRESS = "loader.progress"
    LOADER_FINISHED = "loader.finished"
    LAUNCH_STARTED = "launch.started"
    LAUNCH_OUTPUT = "launch.output"
    LAUNCH_EXITED = "launch.exited"
    WARNING = "warning"
    INFO = "info"


class ProgressEvent(BaseModel):
    """Structured event emitted by core operations."""

    kind: EventKind
    message: str
    current: int | None = None
    total: int | None = None
    package: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class EventSink(Protocol):
    """Async consumer for ``ProgressEvent`` instances."""

    async def emit(self, event: ProgressEvent) -> None:
        """Handle an emitted progress event."""
        ...


class NullEventSink:
    """No-op default ``EventSink`` used in headless runs and tests."""

    async def emit(self, event: ProgressEvent) -> None:
        return None
