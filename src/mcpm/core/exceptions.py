"""Domain exception hierarchy for ``mcpm.core``."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcpm.core.models.common import SourceType


class McpmError(Exception):
    """Base exception for all mcpm domain errors."""


class ManifestError(McpmError):
    """Raised when ``modlist.toml`` is missing, malformed, or invalid."""


class LockfileError(McpmError):
    """Raised when ``mods.lock`` is unreadable, corrupted, or incompatible."""


class SourceError(McpmError):
    """Raised when a remote package provider fails or returns an invalid response."""

    def __init__(
        self,
        message: str,
        *,
        source: SourceType | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.status_code = status_code


class PackageNotFoundError(SourceError):
    """Raised when a requested project, version, or hash does not exist on a source."""

    def __init__(
        self,
        identifier: str,
        *,
        source: SourceType | None = None,
    ) -> None:
        prefix = f"[{source.value}] " if source is not None else ""
        super().__init__(f"{prefix}Package not found: {identifier}", source=source, status_code=404)
        self.identifier = identifier


class RateLimitError(SourceError):
    """Raised when a provider rejects a request due to rate limiting."""

    def __init__(
        self,
        message: str = "Provider rate limit exceeded",
        *,
        source: SourceType | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, source=source, status_code=429)
        self.retry_after_seconds = retry_after_seconds


class UnsupportedCapabilityError(SourceError):
    """Raised when calling an operation a provider does not support."""


class ResolutionError(McpmError):
    """Raised when dependency resolution cannot satisfy all version/loader constraints."""

    def __init__(self, message: str, *, conflicts: list[str] | None = None) -> None:
        super().__init__(message)
        self.conflicts = conflicts or []


class InspectionError(McpmError):
    """Raised when deep .jar metadata extraction fails."""


class DownloadError(McpmError):
    """Raised when downloading a mod artifact fails across all fallback URLs."""


class LoaderError(McpmError):
    """Raised when resolving, downloading, or installing a mod loader fails."""


class JavaNotFoundError(LoaderError):
    """Raised when an installer or runtime requires a Java executable that could not be found."""


class AuthError(McpmError):
    """Raised when Microsoft OAuth authentication or token refresh fails."""


class LaunchError(McpmError):
    """Raised when preparing or spawning a Minecraft client or server process fails."""


class HashMismatchError(DownloadError):
    """Raised when a downloaded or cached file fails cryptographic verification."""

    def __init__(
        self,
        filename: str,
        *,
        algorithm: str,
        expected: str,
        actual: str,
    ) -> None:
        super().__init__(
            f"Hash mismatch for {filename} ({algorithm}): expected {expected}, got {actual}"
        )
        self.filename = filename
        self.algorithm = algorithm
        self.expected = expected
        self.actual = actual
