"""Provider-normalized package, release, dependency, and search models."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    FileHashes,
    MetadataOrigin,
    ModLoader,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)


class PackageFile(BaseModel):
    """A downloadable file attached to a package release."""

    model_config = ConfigDict(frozen=True)

    filename: str = Field(min_length=1)
    url: HttpUrl
    size: int = Field(ge=0)
    hashes: FileHashes = Field(default_factory=FileHashes)
    primary: bool = True


class DependencySpec(BaseModel):
    """A dependency or conflict edge declared by a package release.

    Platform APIs (Modrinth, CurseForge) typically identify dependencies by
    ``project_ref``, whereas deep JAR inspection (``fabric.mod.json``,
    ``mods.toml``, ``neoforge.mods.toml``) identifies them by runtime ``mod_id``.
    At least one of ``project_ref`` or ``mod_id`` must be populated.
    """

    model_config = ConfigDict(frozen=True)

    project_ref: ProviderRef | None = None
    mod_id: str | None = None
    version_range: str | None = None
    kind: DependencyKind = DependencyKind.REQUIRED
    origin: MetadataOrigin = MetadataOrigin.PLATFORM_API

    @model_validator(mode="after")
    def _require_identifier(self) -> DependencySpec:
        if self.project_ref is None and not self.mod_id:
            msg = "DependencySpec requires at least one of 'project_ref' or 'mod_id'"
            raise ValueError(msg)
        return self


class EmbeddedMod(BaseModel):
    """A library or sub-mod bundled inside a parent archive (e.g. ``META-INF/jars/``)."""

    model_config = ConfigDict(frozen=True)

    mod_id: str = Field(min_length=1)
    version: str | None = None
    filename: str | None = None


class PackageRelease(BaseModel):
    """A concrete, installable version of a mod from a package source."""

    ref: ProviderRef
    version_number: str = Field(min_length=1)
    name: str | None = None
    channel: ReleaseChannel = ReleaseChannel.RELEASE
    game_versions: list[str] = Field(default_factory=list)
    loaders: list[ModLoader] = Field(default_factory=list)
    files: list[PackageFile] = Field(default_factory=list)
    dependencies: list[DependencySpec] = Field(default_factory=list)
    embedded_mods: list[EmbeddedMod] = Field(default_factory=list)
    mod_ids: list[str] = Field(
        default_factory=list,
        description="Runtime loader mod IDs declared inside the archive.",
    )
    provides: list[str] = Field(
        default_factory=list,
        description="Virtual/alias mod IDs satisfied by this release (e.g. Fabric/Quilt provides).",
    )
    environment: EnvironmentSupport = Field(default_factory=EnvironmentSupport)
    published_at: datetime | None = None
    changelog: str | None = None
    metadata_inspected: bool = False

    @model_validator(mode="after")
    def _validate_release_ref(self) -> PackageRelease:
        if not self.ref.version_id:
            msg = "PackageRelease.ref must include a non-empty 'version_id'"
            raise ValueError(msg)
        return self

    @property
    def primary_file(self) -> PackageFile | None:
        """Return the primary downloadable artifact, falling back to the first file."""
        for file in self.files:
            if file.primary:
                return file
        return self.files[0] if self.files else None

    def supports(self, *, game_version: str, loader: ModLoader) -> bool:
        """Return True if this release explicitly targets the given MC version and loader."""
        return game_version in self.game_versions and loader in self.loaders

    def satisfied_mod_ids(self) -> set[str]:
        """All runtime mod IDs satisfied when this release is installed."""
        ids = set(self.mod_ids) | set(self.provides)
        ids.update(embedded.mod_id for embedded in self.embedded_mods)
        return ids


class PackageProject(BaseModel):
    """Project-level metadata normalized across Modrinth, CurseForge, GitHub, and Direct URLs."""

    ref: ProviderRef
    slug: str = Field(min_length=1)
    name: str = Field(min_length=1)
    summary: str = ""
    authors: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    environment: EnvironmentSupport = Field(default_factory=EnvironmentSupport)
    icon_url: HttpUrl | None = None
    project_url: HttpUrl | None = None
    source_url: HttpUrl | None = None
    downloads: int | None = Field(default=None, ge=0)
    updated_at: datetime | None = None
    external_ids: dict[SourceType, str] = Field(
        default_factory=dict,
        description="Known cross-platform project IDs for deduplication.",
    )


SearchSort = Literal["relevance", "downloads", "updated", "newest"]


class SearchQuery(BaseModel):
    """Normalized query parameters for provider search and GUI autocomplete."""

    query: str = ""
    game_version: str | None = None
    loader: ModLoader | None = None
    categories: list[str] = Field(default_factory=list)
    sort: SearchSort = "relevance"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class SearchResult(BaseModel):
    """Paginated search response returned by a ``PackageSource``."""

    source: SourceType
    query: str
    hits: list[PackageProject] = Field(default_factory=list)
    total_hits: int = Field(default=0, ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1)
