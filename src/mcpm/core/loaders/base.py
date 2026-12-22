"""Unified ``LoaderProvider`` interface and ``LoaderRegistry``."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from types import TracebackType
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from mcpm.core.exceptions import LoaderError
from mcpm.core.models.common import FileHashes, InstallSide, ModLoader
from mcpm.core.models.lockfile import LoaderArtifactKind, LockedLoader
from mcpm.core.solver.versions import ModVersion, VersionRange


class LoaderVersion(BaseModel):
    """A concrete mod loader version available for a Minecraft release."""

    model_config = ConfigDict(frozen=True)

    loader: ModLoader
    version: str = Field(min_length=1)
    minecraft_version: str = Field(min_length=1)
    stable: bool = True
    recommended: bool = False


class LoaderArtifact(BaseModel):
    """Downloadable mod loader artifact (client profile, server jar, or installer jar)."""

    model_config = ConfigDict(frozen=True)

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

    def to_locked_loader(self) -> LockedLoader:
        """Convert this resolved artifact into a lockfile ``LockedLoader`` entry."""
        return LockedLoader(
            loader=self.loader,
            version=self.version,
            minecraft_version=self.minecraft_version,
            side=self.side,
            artifact_kind=self.artifact_kind,
            filename=self.filename,
            url=self.url,
            hashes=self.hashes,
            installer_version=self.installer_version,
            profile_id=self.profile_id,
        )


class LoaderProvider(ABC):
    """Abstract async provider for querying mod loader versions and artifacts."""

    @property
    @abstractmethod
    def loader_type(self) -> ModLoader:
        """The ``ModLoader`` handled by this provider."""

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
        """Release underlying HTTP resources."""
        return None

    @abstractmethod
    async def list_versions(
        self,
        mc_version: str,
        *,
        stable_only: bool = False,
    ) -> list[LoaderVersion]:
        """List available loader versions for ``mc_version``, ordered newest-first."""

    async def resolve_version(
        self,
        mc_version: str,
        *,
        pinned: str | None = None,
        constraints: Sequence[str] = (),
        stable_only: bool = True,
    ) -> LoaderVersion:
        """Select a loader version for ``mc_version`` honoring ``pinned`` and mod constraints."""
        available = await self.list_versions(mc_version, stable_only=False)
        if not available:
            raise LoaderError(
                f"No {self.loader_type.value} loader versions available for Minecraft {mc_version}"
            )

        parsed_constraints = [
            (raw, VersionRange.parse(raw))
            for raw in constraints
            if raw and raw.strip() and raw.strip() != "*"
        ]

        if pinned is not None:
            pinned_clean = pinned.strip()
            matched = next((v for v in available if v.version == pinned_clean), None)
            if matched is None:
                raise LoaderError(
                    f"Pinned {self.loader_type.value} version {pinned_clean!r} is not "
                    f"available for Minecraft {mc_version}"
                )
            for raw_spec, rng in parsed_constraints:
                if not rng.contains(matched.version):
                    raise LoaderError(
                        f"Pinned {self.loader_type.value} version {matched.version} does not "
                        f"satisfy mod loader constraint {raw_spec!r}"
                    )
            return matched

        compatible = [
            v
            for v in available
            if all(rng.contains(v.version) for _, rng in parsed_constraints)
        ]
        if not compatible:
            specs = ", ".join(raw for raw, _ in parsed_constraints)
            raise LoaderError(
                f"No {self.loader_type.value} version for Minecraft {mc_version} satisfies "
                f"constraints: {specs}"
            )

        pool = [v for v in compatible if v.stable] if stable_only else compatible
        if not pool:
            pool = compatible

        pool.sort(
            key=lambda v: (
                1 if v.recommended else 0,
                1 if v.stable else 0,
                ModVersion.parse(v.version),
            ),
            reverse=True,
        )
        return pool[0]

    @abstractmethod
    async def get_artifact(
        self,
        mc_version: str,
        loader_version: str,
        *,
        side: InstallSide = InstallSide.CLIENT,
    ) -> LoaderArtifact:
        """Build the downloadable ``LoaderArtifact`` for a resolved loader version."""


class LoaderRegistry:
    """Registry holding ``LoaderProvider`` instances for Fabric, Quilt, NeoForge, and Forge."""

    def __init__(self, providers: Sequence[LoaderProvider] = ()) -> None:
        self._providers: dict[ModLoader, LoaderProvider] = {}
        for provider in providers:
            self.register(provider)

    def register(self, provider: LoaderProvider) -> None:
        self._providers[provider.loader_type] = provider

    def get(self, loader: ModLoader) -> LoaderProvider:
        try:
            return self._providers[loader]
        except KeyError as exc:
            raise LoaderError(f"No LoaderProvider registered for {loader.value!r}") from exc

    async def __aenter__(self) -> Self:
        for provider in self._providers.values():
            await provider.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._providers:
            await asyncio.gather(*(p.aclose() for p in self._providers.values()))
