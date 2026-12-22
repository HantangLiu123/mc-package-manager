"""Mod loader version discovery, artifact resolution, and runtime installation."""

from mcpm.core.loaders.base import LoaderArtifact, LoaderProvider, LoaderRegistry, LoaderVersion
from mcpm.core.loaders.fabric import FABRIC_META_BASE, FabricLoaderProvider
from mcpm.core.loaders.forge import FORGE_MAVEN_BASE, FORGE_PROMOTIONS_URL, ForgeLoaderProvider
from mcpm.core.loaders.installer import (
    SERVER_MARKER_FILENAME,
    ClientInstallBackend,
    LoaderInstaller,
    LoaderInstallResult,
    MinecraftLauncherLibBackend,
    default_profile_id,
    default_runtime_dir,
    find_java,
)
from mcpm.core.loaders.neoforge import NEOFORGE_MAVEN_BASE, NeoForgeLoaderProvider
from mcpm.core.loaders.quilt import QUILT_META_BASE, QuiltLoaderProvider


def create_default_loader_registry() -> LoaderRegistry:
    """Create a ``LoaderRegistry`` pre-populated with Fabric, Quilt, NeoForge, and Forge."""
    return LoaderRegistry(
        [
            FabricLoaderProvider(),
            QuiltLoaderProvider(),
            NeoForgeLoaderProvider(),
            ForgeLoaderProvider(),
        ]
    )


__all__ = [
    "FABRIC_META_BASE",
    "FORGE_MAVEN_BASE",
    "FORGE_PROMOTIONS_URL",
    "NEOFORGE_MAVEN_BASE",
    "QUILT_META_BASE",
    "SERVER_MARKER_FILENAME",
    "ClientInstallBackend",
    "FabricLoaderProvider",
    "ForgeLoaderProvider",
    "LoaderArtifact",
    "LoaderInstallResult",
    "LoaderInstaller",
    "LoaderProvider",
    "LoaderRegistry",
    "LoaderVersion",
    "MinecraftLauncherLibBackend",
    "NeoForgeLoaderProvider",
    "QuiltLoaderProvider",
    "create_default_loader_registry",
    "default_profile_id",
    "default_runtime_dir",
    "find_java",
]
