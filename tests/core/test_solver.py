"""Unit tests for ``ModVersion``, ``VersionRange``, and ``DependencyResolver``."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from mcpm.core.exceptions import PackageNotFoundError, ResolutionError
from mcpm.core.models import (
    DependencyKind,
    DependencySpec,
    FileHashes,
    InstanceConfig,
    ModEntry,
    ModLoader,
    ModManifest,
    PackageFile,
    PackageProject,
    PackageRelease,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)
from mcpm.core.solver import DependencyResolver, ModVersion, VersionRange
from mcpm.core.sources import PackageSource, SourceCapabilities, SourceRegistry


def test_mod_version_parsing_and_ordering() -> None:
    assert ModVersion.parse("mc1.21.4-0.6.5-fabric") == ModVersion.parse("0.6.5")
    assert ModVersion.parse("0.110.0+1.21.4") > ModVersion.parse("0.109.2+1.21.4")
    assert ModVersion.parse("1.0.0-beta.1") < ModVersion.parse("1.0.0")
    assert ModVersion.parse("1.21.4-0.14.3") == ModVersion.parse("0.14.3")


def test_version_range_semver_fabric_and_maven() -> None:
    assert VersionRange.parse("^0.6.0").contains("mc1.21.4-0.6.5-fabric")
    assert not VersionRange.parse("^0.6.0").contains("0.7.0")
    assert VersionRange.parse("~1.2.3").contains("1.2.9")
    assert not VersionRange.parse("~1.2.3").contains("1.3.0")
    assert VersionRange.parse(">=1.0.0 <2.0.0").contains("1.5.2")
    assert not VersionRange.parse(">=1.0.0 <2.0.0").contains("2.0.0")
    assert VersionRange.parse("1.2.* || >=3.0.0").contains("1.2.8")
    assert VersionRange.parse("1.2.* || >=3.0.0").contains("3.1.0")
    assert not VersionRange.parse("1.2.* || >=3.0.0").contains("2.0.0")
    assert VersionRange.parse("[1.0.0,2.0.0)").contains("1.0.0")
    assert not VersionRange.parse("[1.0.0,2.0.0)").contains("2.0.0")
    assert VersionRange.parse("(1.0.0,2.0.0]").contains("2.0.0")
    assert not VersionRange.parse("(1.0.0,2.0.0]").contains("1.0.0")


class _MemorySource(PackageSource):
    def __init__(
        self,
        projects: dict[str, PackageProject],
        releases: dict[str, list[PackageRelease]],
    ) -> None:
        self._projects = projects
        self._by_slug = {proj.slug: proj for proj in projects.values()}
        self._releases = releases

    @property
    def source_type(self) -> SourceType:
        return SourceType.MODRINTH

    @property
    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(search=False, hash_lookup=False, batch_lookup=True)

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        if project_id_or_slug in self._projects:
            return self._projects[project_id_or_slug]
        if project_id_or_slug in self._by_slug:
            return self._by_slug[project_id_or_slug]
        raise PackageNotFoundError(project_id_or_slug, source=SourceType.MODRINTH)

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        project = await self.get_project(project_id_or_slug)
        return list(self._releases.get(project.ref.project_id, []))

    async def get_release(self, project_id_or_slug: str, version_id: str) -> PackageRelease:
        for rel in await self.get_releases(project_id_or_slug):
            if rel.ref.version_id == version_id:
                return rel
        raise PackageNotFoundError(version_id, source=SourceType.MODRINTH)


def _make_project(pid: str, slug: str) -> PackageProject:
    return PackageProject(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id=pid, slug=slug),
        slug=slug,
        name=slug,
    )


def _make_release(
    pid: str,
    ver_id: str,
    version_number: str,
    deps: list[DependencySpec] | None = None,
    day: int = 1,
) -> PackageRelease:
    return PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id=pid, version_id=ver_id),
        version_number=version_number,
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename=f"{pid}-{version_number}.jar",
                url=f"https://example.com/{pid}-{version_number}.jar",
                size=100,
                hashes=FileHashes(
                    sha512=hashlib.sha512(f"{pid}:{ver_id}".encode()).hexdigest()
                ),
            )
        ],
        dependencies=deps or [],
        published_at=datetime(2025, 1, day, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_solver_diamond_backtracking() -> None:
    """App A needs LibC <2.0, App B needs LibC >=1.2; LibC has 2.0.0 and 1.5.0 -> picks 1.5.0."""
    projects = {
        "mod-a": _make_project("mod-a", "alpha"),
        "mod-b": _make_project("mod-b", "beta"),
        "lib-c": _make_project("lib-c", "common-lib"),
    }
    releases = {
        "mod-a": [
            _make_release(
                "mod-a",
                "a-1",
                "1.0.0",
                deps=[
                    DependencySpec(
                        project_ref=ProviderRef(source=SourceType.MODRINTH, project_id="lib-c"),
                        version_range=">=1.0.0 <2.0.0",
                        kind=DependencyKind.REQUIRED,
                    )
                ],
            )
        ],
        "mod-b": [
            _make_release(
                "mod-b",
                "b-1",
                "1.0.0",
                deps=[
                    DependencySpec(
                        project_ref=ProviderRef(source=SourceType.MODRINTH, project_id="lib-c"),
                        version_range=">=1.2.0",
                        kind=DependencyKind.REQUIRED,
                    )
                ],
            )
        ],
        "lib-c": [
            _make_release("lib-c", "c-200", "2.0.0", day=20),
            _make_release("lib-c", "c-150", "1.5.0", day=15),
            _make_release("lib-c", "c-100", "1.0.0", day=10),
        ],
    }

    manifest = ModManifest(
        instance=InstanceConfig(name="pack", minecraft_version="1.21.4", loader=ModLoader.FABRIC),
        mods={
            "alpha": ModEntry(source=SourceType.MODRINTH, slug="alpha"),
            "beta": ModEntry(source=SourceType.MODRINTH, slug="beta"),
        },
    )

    async with SourceRegistry([_MemorySource(projects, releases)]) as registry:
        result = await DependencyResolver(registry).resolve(manifest)

    by_name = result.lockfile.by_name()
    assert set(by_name.keys()) == {"alpha", "beta", "common-lib"}
    assert by_name["common-lib"].version == "1.5.0"
    assert by_name["common-lib"].explicit is False
    assert by_name["alpha"].explicit is True


@pytest.mark.asyncio
async def test_solver_incompatibility_backtracking_and_failure() -> None:
    """Mod A 2.0 is incompatible with Mod B, but Mod A 1.0 is compatible -> backtracks to A 1.0."""
    projects = {
        "mod-a": _make_project("mod-a", "mod-a"),
        "mod-b": _make_project("mod-b", "mod-b"),
    }
    releases = {
        "mod-a": [
            _make_release(
                "mod-a",
                "a-2",
                "2.0.0",
                day=20,
                deps=[
                    DependencySpec(
                        project_ref=ProviderRef(source=SourceType.MODRINTH, project_id="mod-b"),
                        kind=DependencyKind.INCOMPATIBLE,
                    )
                ],
            ),
            _make_release("mod-a", "a-1", "1.0.0", day=10),
        ],
        "mod-b": [_make_release("mod-b", "b-1", "1.0.0", day=10)],
    }
    manifest = ModManifest(
        instance=InstanceConfig(name="pack", minecraft_version="1.21.4", loader=ModLoader.FABRIC),
        mods={
            "mod-a": ModEntry(source=SourceType.MODRINTH, slug="mod-a"),
            "mod-b": ModEntry(source=SourceType.MODRINTH, slug="mod-b"),
        },
    )

    async with SourceRegistry([_MemorySource(projects, releases)]) as registry:
        resolved = await DependencyResolver(registry).resolve(manifest)
        assert resolved.lockfile.by_name()["mod-a"].version == "1.0.0"

        # If manifest pins mod-a to >=2.0.0, resolution must fail with ResolutionError.
        manifest_conflict = manifest.model_copy(
            update={
                "mods": {
                    "mod-a": ModEntry(source=SourceType.MODRINTH, slug="mod-a", version=">=2.0.0"),
                    "mod-b": ModEntry(source=SourceType.MODRINTH, slug="mod-b"),
                }
            }
        )
        with pytest.raises(ResolutionError, match="incompatible"):
            await DependencyResolver(registry).resolve(manifest_conflict)
