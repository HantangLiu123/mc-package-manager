"""Declarative ``modlist.toml`` manifest schema."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, HttpUrl, model_validator

from mcpm.core.models.common import (
    InstallSide,
    ModLoader,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)


class InstanceConfig(BaseModel):
    """Target Minecraft runtime environment for this modpack/instance."""

    name: str = Field(min_length=1)
    minecraft_version: str = Field(min_length=1, examples=["1.21.4"])
    loader: ModLoader
    loader_version: str | None = Field(
        default=None,
        description="Pinned mod loader version; None resolves the recommended loader version.",
    )
    side: InstallSide = InstallSide.CLIENT
    manage_loader: bool = Field(
        default=True,
        description=(
            "Whether mcpm manages and installs the mod loader alongside mods. "
            "Set to false when using an external launcher (e.g. Prism) for loader setup."
        ),
    )


class SourcePriorityConfig(BaseModel):
    """Ordered provider fallback chain and allowed release stability channels."""

    order: list[SourceType] = Field(
        default_factory=lambda: [
            SourceType.MODRINTH,
            SourceType.CURSEFORGE,
            SourceType.GITHUB,
        ]
    )
    allow_channels: list[ReleaseChannel] = Field(
        default_factory=lambda: [ReleaseChannel.RELEASE]
    )


class ModEntry(BaseModel):
    """A user-declared mod requirement inside ``modlist.toml``.

    Supports both full table entries and concise string shorthand in TOML:
    - ``sodium = "modrinth:sodium"``
    - ``sodium = "modrinth:sodium@0.6.5"``
    - ``sodium = { source = "modrinth", slug = "sodium", version = "^0.6.0" }``
    - ``custom = { source = "direct", url = "https://example.com/mod.jar" }``
    """

    source: SourceType | None = None
    id: str | None = None
    slug: str | None = None
    url: HttpUrl | None = None
    version: str = "*"
    channel: ReleaseChannel | None = None
    side: InstallSide | None = None
    pinned: bool = False
    optional: bool = False
    enabled: bool = True

    @model_validator(mode="before")
    @classmethod
    def _coerce_shorthand(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith(("http://", "https://")):
                return {"source": SourceType.DIRECT, "url": text}
            if ":" in text:
                ref = ProviderRef.parse(text)
                return {
                    "source": ref.source,
                    "slug": ref.project_id,
                    "version": ref.version_id or "*",
                }
            # Bare version constraint string (key in [mods] acts as the slug).
            return {"version": text or "*"}
        return value

    @model_validator(mode="after")
    def _validate_direct_url(self) -> ModEntry:
        if self.source is SourceType.DIRECT and self.url is None:
            msg = "ModEntry with source='direct' must specify 'url'"
            raise ValueError(msg)
        if self.url is not None and self.source is None:
            self.source = SourceType.DIRECT
        return self

    def target_identifier(self, fallback_name: str) -> str:
        """Resolve the project ID, slug, or URL used to query the provider."""
        if self.source is SourceType.DIRECT and self.url is not None:
            return str(self.url)
        return self.id or self.slug or fallback_name


class ModManifest(BaseModel):
    """Root schema for ``modlist.toml``."""

    schema_version: int = Field(default=1, ge=1)
    instance: InstanceConfig
    sources: SourcePriorityConfig = Field(default_factory=SourcePriorityConfig)
    mods: dict[str, ModEntry] = Field(default_factory=dict)
    overrides: dict[str, str] = Field(
        default_factory=dict,
        description="Optional forced version constraints keyed by mod name or mod_id.",
    )

    def active_mods(self) -> dict[str, ModEntry]:
        """Return only enabled mod entries compatible with the configured instance side."""
        result: dict[str, ModEntry] = {}
        for name, entry in self.mods.items():
            if not entry.enabled:
                continue
            if (
                entry.side is not None
                and self.instance.side is not InstallSide.BOTH
                and entry.side is not InstallSide.BOTH
                and entry.side is not self.instance.side
            ):
                continue
            result[name] = entry
        return result
