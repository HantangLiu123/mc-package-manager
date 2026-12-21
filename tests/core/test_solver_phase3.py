"""Integration tests for Phase 3 JAR-inspection-assisted dependency resolution."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime

import httpx
import pytest
import respx

from mcpm.core.exceptions import PackageNotFoundError, ResolutionError
from mcpm.core.inspector import JarInspector
from mcpm.core.models import (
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
from mcpm.core.solver import DependencyResolver
from mcpm.core.sources import PackageSource, SourceCapabilities, SourceRegistry


def _make_jar(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


class _MemoryProvider(PackageSource):
    def __init__(
        self,
        projects: dict[str, PackageProject],
        releases: dict[str, list[PackageRelease]],
    ) -> None:
        self._projects = projects
        self._by_slug = {p.slug: p for p in projects.values()}
        self._releases = releases

    @property
    def source_type(self) -> SourceType:
        return SourceType.MODRINTH

    @property
    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(search=False, hash_lookup=False, dependency_metadata=True)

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
        proj = await self.get_project(project_id_or_slug)
        return list(self._releases.get(proj.ref.project_id, []))

    async def get_release(self, project_id_or_slug: str, version_id: str) -> PackageRelease:
        for rel in await self.get_releases(project_id_or_slug):
            if rel.ref.version_id == version_id:
                return rel
        raise PackageNotFoundError(version_id, source=SourceType.MODRINTH)


def _proj(pid: str, slug: str) -> PackageProject:
    return PackageProject(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id=pid, slug=slug),
        slug=slug,
        name=slug,
    )


def _rel(pid: str, vid: str, ver: str, url: str, jar_bytes: bytes, day: int = 1) -> PackageRelease:
    return PackageRelease(
        ref=ProviderRef(source=SourceType.MODRINTH, project_id=pid, version_id=vid),
        version_number=ver,
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename=f"{pid}-{ver}.jar",
                url=url,
                size=len(jar_bytes),
                hashes=FileHashes(sha512=hashlib.sha512(jar_bytes).hexdigest()),
            )
        ],
        published_at=datetime(2025, 1, day, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_solver_discovers_undeclared_jar_dependency_and_respects_jar_in_jar() -> None:
    """Author forgot to declare fabric-api on Modrinth, AND embedded bundled-lib via Jar-in-Jar.
    Solver must pull fabric-api >=0.110.0 and NOT try to download bundled-lib externally.
    """
    embedded_jar = _make_jar(
        {"fabric.mod.json": json.dumps({"id": "bundled-lib", "version": "1.2.0"})}
    )
    app_jar = _make_jar(
        {
            "fabric.mod.json": json.dumps(
                {
                    "id": "cool-mod",
                    "version": "1.0.0",
                    "depends": {
                        "minecraft": "1.21.4",
                        "fabric-api": ">=0.110.0 <0.115.0",
                        "bundled-lib": ">=1.0.0",
                    },
                    "jars": [{"file": "META-INF/jars/bundled-lib-1.2.0.jar"}],
                }
            ),
            "META-INF/jars/bundled-lib-1.2.0.jar": embedded_jar,
        }
    )
    fapi_112 = _make_jar(
        {"fabric.mod.json": json.dumps({"id": "fabric-api", "version": "0.112.0"})}
    )
    fapi_116 = _make_jar(
        {"fabric.mod.json": json.dumps({"id": "fabric-api", "version": "0.116.0"})}
    )

    projects = {
        "COOL": _proj("COOL", "cool-mod"),
        "FAPI": _proj("FAPI", "fabric-api"),
    }
    releases = {
        "COOL": [_rel("COOL", "c1", "1.0.0", "https://cdn.test/cool-1.0.0.jar", app_jar)],
        "FAPI": [
            _rel("FAPI", "f116", "0.116.0", "https://cdn.test/fapi-0.116.0.jar", fapi_116, day=20),
            _rel("FAPI", "f112", "0.112.0", "https://cdn.test/fapi-0.112.0.jar", fapi_112, day=10),
        ],
    }

    manifest = ModManifest(
        instance=InstanceConfig(name="pack", minecraft_version="1.21.4", loader=ModLoader.FABRIC),
        mods={"cool-mod": ModEntry(source=SourceType.MODRINTH, slug="cool-mod")},
    )

    with respx.mock() as router:
        for url, payload in [
            ("https://cdn.test/cool-1.0.0.jar", app_jar),
            ("https://cdn.test/fapi-0.116.0.jar", fapi_116),
            ("https://cdn.test/fapi-0.112.0.jar", fapi_112),
        ]:
            router.get(url).mock(return_value=httpx.Response(200, content=payload))

        async with (
            SourceRegistry([_MemoryProvider(projects, releases)]) as registry,
            JarInspector() as inspector,
        ):
            result = await DependencyResolver(
                registry, inspector=inspector, inspect_mode="auto"
            ).resolve(manifest)

    by_name = result.lockfile.by_name()
    assert set(by_name.keys()) == {"cool-mod", "fabric-api"}
    # Enforced JAR SemVer range >=0.110.0 <0.115.0 -> picked 0.112.0 instead of 0.116.0!
    assert by_name["fabric-api"].version == "0.112.0"
    assert by_name["cool-mod"].mod_ids == ["cool-mod"]
    assert [e.mod_id for e in by_name["cool-mod"].embedded_mods] == ["bundled-lib"]
    assert any(dep.name == "fabric-api" for dep in by_name["cool-mod"].dependencies)
    assert result.warnings == []


@pytest.mark.asyncio
async def test_solver_enforces_jar_minecraft_constraint_and_versioned_breaks() -> None:
    """1. Rejects mis-tagged release whose fabric.mod.json targets 1.20.1 instead of 1.21.4.
    2. Enforces JAR-declared `breaks` with version range (blocks incompatible version).
    """
    mistagged_jar = _make_jar(
        {
            "fabric.mod.json": json.dumps(
                {
                    "id": "sodium",
                    "version": "0.6.9",
                    "depends": {"minecraft": "~1.20.1"},
                }
            )
        }
    )
    valid_sodium_jar = _make_jar(
        {
            "fabric.mod.json": json.dumps(
                {
                    "id": "sodium",
                    "version": "0.6.5",
                    "depends": {"minecraft": "1.21.4"},
                    "breaks": {"indium": "<1.0.30"},
                }
            )
        }
    )
    indium_old_jar = _make_jar(
        {"fabric.mod.json": json.dumps({"id": "indium", "version": "1.0.25"})}
    )
    indium_new_jar = _make_jar(
        {"fabric.mod.json": json.dumps({"id": "indium", "version": "1.0.35"})}
    )

    projects = {
        "SOD": _proj("SOD", "sodium"),
        "IND": _proj("IND", "indium"),
    }
    releases = {
        "SOD": [
            _rel("SOD", "s69", "0.6.9", "https://cdn.test/sod-69.jar", mistagged_jar, day=20),
            _rel("SOD", "s65", "0.6.5", "https://cdn.test/sod-65.jar", valid_sodium_jar, day=10),
        ],
        "IND": [
            _rel("IND", "i35", "1.0.35", "https://cdn.test/ind-35.jar", indium_new_jar, day=20),
            _rel("IND", "i25", "1.0.25", "https://cdn.test/ind-25.jar", indium_old_jar, day=10),
        ],
    }

    with respx.mock() as router:
        for url, payload in [
            ("https://cdn.test/sod-69.jar", mistagged_jar),
            ("https://cdn.test/sod-65.jar", valid_sodium_jar),
            ("https://cdn.test/ind-35.jar", indium_new_jar),
            ("https://cdn.test/ind-25.jar", indium_old_jar),
        ]:
            router.get(url).mock(return_value=httpx.Response(200, content=payload))

        async with (
            SourceRegistry([_MemoryProvider(projects, releases)]) as registry,
            JarInspector() as inspector,
        ):
            # Case 1: mistagged 0.6.9 rejected -> picks 0.6.5 + compatible indium 1.0.35
            manifest_ok = ModManifest(
                instance=InstanceConfig(
                    name="pack", minecraft_version="1.21.4", loader=ModLoader.FABRIC
                ),
                mods={
                    "sodium": ModEntry(source=SourceType.MODRINTH, slug="sodium"),
                    "indium": ModEntry(source=SourceType.MODRINTH, slug="indium"),
                },
            )
            res = await DependencyResolver(
                registry, inspector=inspector, inspect_mode="always"
            ).resolve(manifest_ok)
            assert res.lockfile.by_name()["sodium"].version == "0.6.5"
            assert res.lockfile.by_name()["indium"].version == "1.0.35"

            # Case 2: pinning indium to <1.0.30 triggers JAR `breaks` conflict!
            manifest_broken = manifest_ok.model_copy(
                update={
                    "mods": {
                        "sodium": ModEntry(source=SourceType.MODRINTH, slug="sodium"),
                        "indium": ModEntry(
                            source=SourceType.MODRINTH, slug="indium", version="1.0.25"
                        ),
                    }
                }
            )
            with pytest.raises(ResolutionError, match="incompatible"):
                await DependencyResolver(
                    registry, inspector=inspector, inspect_mode="always"
                ).resolve(manifest_broken)
