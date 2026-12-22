"""Deterministic ``mods.lock`` schema for reproducible installs and multiplayer syncing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    FileHashes,
    InstallSide,
    ModLoader,
    ProviderRef,
    SourceType,
)
from mcpm.core.models.package import EmbeddedMod

LoaderArtifactKind = Literal["profile_json", "server_jar", "installer_jar"]


class LockedLoader(BaseModel):
    """Exact mod loader version and downloadable artifact pinned in ``mods.lock``."""

    loader: ModLoader
    version: str = Field(min_length=1)
    minecraft_version: str = Field(min_length=1)
    side: InstallSide = InstallSide.CLIENT
    artifact_kind: LoaderArtifactKind
    filename: str = Field(min_length=1)
    url: HttpUrl
    hashes: FileHashes = Field(default_factory=FileHashes)
    installer_version: str | None = None
    profile_id: str | None = None


class LockedDependency(BaseModel):
    """Directed edge in the resolved lockfile dependency graph."""

    name: str = Field(min_length=1)
    kind: DependencyKind = DependencyKind.REQUIRED


class LockedPackage(BaseModel):
    """Exact, verifiable artifact pinned in ``mods.lock``."""

    name: str = Field(min_length=1, description="Canonical package key in the lockfile.")
    mod_ids: list[str] = Field(default_factory=list)
    provides: list[str] = Field(default_factory=list)
    source: SourceType
    project_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    filename: str = Field(min_length=1)
    url: HttpUrl
    fallback_urls: list[HttpUrl] = Field(default_factory=list)
    size: int = Field(ge=0)
    hashes: FileHashes
    environment: EnvironmentSupport = Field(default_factory=EnvironmentSupport)
    explicit: bool = Field(
        default=False,
        description="True if directly listed in modlist.toml; False if pulled transitively.",
    )
    dependencies: list[LockedDependency] = Field(default_factory=list)
    embedded_mods: list[EmbeddedMod] = Field(default_factory=list)
    alternate_refs: list[ProviderRef] = Field(
        default_factory=list,
        description="Deduplicated equivalent coordinates on other providers.",
    )

    @property
    def ref(self) -> ProviderRef:
        """Return the primary ``ProviderRef`` for this locked package."""
        return ProviderRef(
            source=self.source,
            project_id=self.project_id,
            slug=self.name,
            version_id=self.version_id,
        )

    def all_download_urls(self) -> list[HttpUrl]:
        """Return primary URL followed by fallback mirror URLs."""
        return [self.url, *self.fallback_urls]


class Lockfile(BaseModel):
    """Root schema for deterministic ``mods.lock`` files."""

    lock_version: int = Field(default=1, ge=1)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    manifest_hash: str = Field(
        min_length=1,
        description="SHA-256 digest of the source modlist.toml to detect drift.",
    )
    minecraft_version: str = Field(min_length=1)
    loader: ModLoader
    loader_version: str | None = None
    loader_artifact: LockedLoader | None = None
    side: InstallSide = InstallSide.CLIENT
    packages: list[LockedPackage] = Field(default_factory=list)

    def canonicalized(self) -> Lockfile:
        """Return a deterministically sorted copy for stable diffs and hashing."""
        sorted_pkgs = [
            pkg.model_copy(
                update={
                    "mod_ids": sorted(set(pkg.mod_ids)),
                    "provides": sorted(set(pkg.provides)),
                    "dependencies": sorted(
                        pkg.dependencies, key=lambda dep: (dep.kind.value, dep.name)
                    ),
                    "alternate_refs": sorted(
                        pkg.alternate_refs, key=lambda ref: ref.release_key
                    ),
                }
            )
            for pkg in sorted(
                self.packages,
                key=lambda p: (p.name.lower(), p.source.value, p.project_id),
            )
        ]
        return self.model_copy(update={"packages": sorted_pkgs})

    def packages_for_side(self, side: InstallSide) -> list[LockedPackage]:
        """Filter locked packages to those compatible with the requested client/server side."""
        return [pkg for pkg in self.packages if pkg.environment.applies_to(side)]

    def by_name(self) -> dict[str, LockedPackage]:
        """Index locked packages by canonical name."""
        return {pkg.name: pkg for pkg in self.packages}
