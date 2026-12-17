"""Unified package provider abstractions, implementations, and multi-source registry."""

from mcpm.core.sources.base import PackageSource, SourceCapabilities
from mcpm.core.sources.modrinth import MODRINTH_API_BASE, ModrinthSource
from mcpm.core.sources.registry import SourceRegistry

__all__ = [
    "MODRINTH_API_BASE",
    "ModrinthSource",
    "PackageSource",
    "SourceCapabilities",
    "SourceRegistry",
]
