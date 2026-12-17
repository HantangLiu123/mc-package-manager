"""Shared enums, identity value objects, and hash models."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")

HashAlgorithm = Literal["sha512", "sha256", "sha1", "murmur2"]


class ModLoader(StrEnum):
    """Supported Minecraft mod loaders."""

    FABRIC = "fabric"
    NEOFORGE = "neoforge"
    FORGE = "forge"
    QUILT = "quilt"


class SourceType(StrEnum):
    """Supported package distribution providers."""

    MODRINTH = "modrinth"
    CURSEFORGE = "curseforge"
    GITHUB = "github"
    DIRECT = "direct"


class ReleaseChannel(StrEnum):
    """Release stability channels."""

    RELEASE = "release"
    BETA = "beta"
    ALPHA = "alpha"


class SideRequirement(StrEnum):
    """Whether a mod is required, optional, or unsupported on a given side."""

    REQUIRED = "required"
    OPTIONAL = "optional"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class InstallSide(StrEnum):
    """Target installation environment for an instance or mod entry."""

    CLIENT = "client"
    SERVER = "server"
    BOTH = "both"


class DependencyKind(StrEnum):
    """Semantic relationship between two packages in the dependency graph."""

    REQUIRED = "required"
    OPTIONAL = "optional"
    INCOMPATIBLE = "incompatible"
    EMBEDDED = "embedded"


class MetadataOrigin(StrEnum):
    """Where a piece of dependency/package metadata came from."""

    PLATFORM_API = "platform_api"
    JAR_METADATA = "jar_metadata"
    MANIFEST = "manifest"


class EnvironmentSupport(BaseModel):
    """Client/server compatibility metadata for a project or release."""

    model_config = ConfigDict(frozen=True)

    client: SideRequirement = SideRequirement.UNKNOWN
    server: SideRequirement = SideRequirement.UNKNOWN

    def applies_to(self, side: InstallSide) -> bool:
        """Return False only when the mod is explicitly unsupported on the target side."""
        if side is InstallSide.CLIENT:
            return self.client is not SideRequirement.UNSUPPORTED
        if side is InstallSide.SERVER:
            return self.server is not SideRequirement.UNSUPPORTED
        return not (
            self.client is SideRequirement.UNSUPPORTED
            and self.server is SideRequirement.UNSUPPORTED
        )


class FileHashes(BaseModel):
    """Cryptographic and platform-specific fingerprints for a mod archive.

    ``sha512`` is preferred for deterministic lockfile verification (Modrinth native).
    ``sha1`` and ``murmur2`` enable cross-platform deduplication against CurseForge
    and existing local ``mods/`` folders.
    """

    model_config = ConfigDict(frozen=True)

    sha512: str | None = None
    sha256: str | None = None
    sha1: str | None = None
    murmur2: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)

    @field_validator("sha512", "sha256", "sha1", mode="before")
    @classmethod
    def _normalize_hex(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if not _HEX_RE.match(cleaned):
            msg = f"Expected hexadecimal digest, got {value!r}"
            raise ValueError(msg)
        return cleaned

    @field_validator("sha512")
    @classmethod
    def _validate_sha512_len(cls, value: str | None) -> str | None:
        if value is not None and len(value) != 128:
            msg = f"SHA-512 digest must be 128 hex characters, got {len(value)}"
            raise ValueError(msg)
        return value

    @field_validator("sha256")
    @classmethod
    def _validate_sha256_len(cls, value: str | None) -> str | None:
        if value is not None and len(value) != 64:
            msg = f"SHA-256 digest must be 64 hex characters, got {len(value)}"
            raise ValueError(msg)
        return value

    @field_validator("sha1")
    @classmethod
    def _validate_sha1_len(cls, value: str | None) -> str | None:
        if value is not None and len(value) != 40:
            msg = f"SHA-1 digest must be 40 hex characters, got {len(value)}"
            raise ValueError(msg)
        return value

    def best_hash(self) -> tuple[HashAlgorithm, str] | None:
        """Return the strongest available digest as ``(algorithm, value)``."""
        if self.sha512 is not None:
            return ("sha512", self.sha512)
        if self.sha256 is not None:
            return ("sha256", self.sha256)
        if self.sha1 is not None:
            return ("sha1", self.sha1)
        if self.murmur2 is not None:
            return ("murmur2", str(self.murmur2))
        return None

    def matches(self, other: FileHashes) -> bool | None:
        """Compare shared hash algorithms between two artifacts.

        Returns:
            ``True`` if at least one shared algorithm matches and none conflict,
            ``False`` if any shared algorithm conflicts,
            ``None`` if there are no overlapping hash algorithms to compare.
        """
        compared = False
        for field_name in ("sha512", "sha256", "sha1", "murmur2"):
            left = getattr(self, field_name)
            right = getattr(other, field_name)
            if left is not None and right is not None:
                compared = True
                if left != right:
                    return False
        return True if compared else None

    def merge(self, other: FileHashes) -> FileHashes:
        """Combine hashes from two sources for the same verified artifact."""
        if self.matches(other) is False:
            msg = "Cannot merge conflicting FileHashes"
            raise ValueError(msg)
        return FileHashes(
            sha512=self.sha512 or other.sha512,
            sha256=self.sha256 or other.sha256,
            sha1=self.sha1 or other.sha1,
            murmur2=self.murmur2 if self.murmur2 is not None else other.murmur2,
        )


class ProviderRef(BaseModel):
    """Canonical coordinate identifying a project (and optionally a version) on a source.

    Examples:
        - ``ProviderRef(source=SourceType.MODRINTH, project_id="AANobbMI", slug="sodium")``
        - ``ProviderRef(source=SourceType.CURSEFORGE, project_id="394468", slug="sodium")``
        - ``ProviderRef(source=SourceType.GITHUB, project_id="CaffeineMC/sodium")``
    """

    model_config = ConfigDict(frozen=True)

    source: SourceType
    project_id: str = Field(min_length=1)
    slug: str | None = None
    version_id: str | None = None

    @property
    def canonical_key(self) -> str:
        """Stable project-level key suitable for dictionaries and graph nodes."""
        return f"{self.source.value}:{self.project_id}"

    @property
    def release_key(self) -> str:
        """Stable version-level key when ``version_id`` is present."""
        if self.version_id is None:
            return self.canonical_key
        return f"{self.source.value}:{self.project_id}@{self.version_id}"

    @classmethod
    def parse(cls, raw: str) -> ProviderRef:
        """Parse a shorthand coordinate like ``'modrinth:sodium'`` or ``'modrinth:AANobbMI@v1'``."""
        text = raw.strip()
        if ":" not in text:
            msg = f"Invalid ProviderRef {raw!r}: expected '<source>:<id>'"
            raise ValueError(msg)
        source_str, rest = text.split(":", 1)
        source = SourceType(source_str.lower())
        if not rest:
            msg = f"Invalid ProviderRef {raw!r}: missing project identifier"
            raise ValueError(msg)
        if source is SourceType.DIRECT:
            return cls(source=source, project_id=rest)
        if "@" in rest:
            project_id, version_id = rest.rsplit("@", 1)
            return cls(source=source, project_id=project_id, version_id=version_id or None)
        return cls(source=source, project_id=rest)

    def with_version(self, version_id: str) -> ProviderRef:
        """Return a copy bound to a specific release version ID."""
        return self.model_copy(update={"version_id": version_id})

    def __str__(self) -> str:
        return self.release_key
