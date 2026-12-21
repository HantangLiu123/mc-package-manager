"""Unified package provider abstractions, implementations, and multi-source registry."""

from mcpm.core.sources.base import PackageSource, SourceCapabilities
from mcpm.core.sources.curseforge import CURSEFORGE_API_BASE, CurseForgeSource
from mcpm.core.sources.direct import DirectUrlSource
from mcpm.core.sources.github import GITHUB_API_BASE, GitHubReleasesSource
from mcpm.core.sources.modrinth import MODRINTH_API_BASE, ModrinthSource
from mcpm.core.sources.registry import SourceRegistry

__all__ = [
    "CURSEFORGE_API_BASE",
    "GITHUB_API_BASE",
    "MODRINTH_API_BASE",
    "CurseForgeSource",
    "DirectUrlSource",
    "GitHubReleasesSource",
    "ModrinthSource",
    "PackageSource",
    "SourceCapabilities",
    "SourceRegistry",
]
