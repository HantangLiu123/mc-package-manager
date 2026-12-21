"""Tests for local/remote HTTP Range ZIP inspection and loader manifest parsers."""

from __future__ import annotations

import hashlib
import io
import json
import random
import zipfile
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx

from mcpm.core.downloader import BlobCache
from mcpm.core.inspector import JarInspector, LocalZipReader, RemoteZipReader, parse_jar_archive
from mcpm.core.models import (
    DependencyKind,
    FileHashes,
    MetadataOrigin,
    ModLoader,
    SideRequirement,
)


def _build_jar(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return buf.getvalue()


def _range_handler(payload: bytes) -> Callable[[httpx.Request], httpx.Response]:
    def _handle(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"},
            )
        range_hdr = request.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            start_s, end_s = range_hdr[6:].split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(payload) - 1)
            chunk = payload[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Content-Length": str(len(chunk)),
                },
            )
        return httpx.Response(200, content=payload)

    return _handle


@pytest.mark.asyncio
async def test_remote_zip_range_requests_avoid_full_download() -> None:
    nested_jar = _build_jar(
        {
            "fabric.mod.json": json.dumps(
                {
                    "schemaVersion": 1,
                    "id": "cloth-basic-math",
                    "version": "0.6.1",
                }
            )
        }
    )
    # Add ~250 KiB of incompressible random dummy class bytecode so full download is large.
    big_blob = random.Random(42).randbytes(250_000)
    jar_bytes = _build_jar(
        {
            "com/example/BigClass.class": big_blob,
            "fabric.mod.json": json.dumps(
                {
                    "schemaVersion": 1,
                    "id": "example-mod",
                    "version": "1.2.3",
                    "name": "Example Mod",
                    "environment": "client",
                    "provides": ["example-compat"],
                    "depends": {
                        "fabricloader": ">=0.16.0",
                        "minecraft": "~1.21.4",
                        "java": ">=21",
                        "fabric-api": ">=0.110.0",
                    },
                    "recommends": {"modmenu": "*"},
                    "breaks": {"old-mod": "<2.0.0"},
                    "jars": [{"file": "META-INF/jars/cloth-basic-math-0.6.1.jar"}],
                }
            ),
            "META-INF/jars/cloth-basic-math-0.6.1.jar": nested_jar,
        }
    )
    assert len(jar_bytes) > 150_000

    url = "https://cdn.example.com/example-mod-1.2.3.jar"
    with respx.mock() as router:
        router.head(url).mock(side_effect=_range_handler(jar_bytes))
        router.get(url).mock(side_effect=_range_handler(jar_bytes))

        async with httpx.AsyncClient() as client:
            reader = RemoteZipReader(client, url)
            meta = await parse_jar_archive(reader)

    assert reader.range_requests_made >= 1
    assert reader.bytes_fetched < len(jar_bytes) // 3
    assert meta.loader is ModLoader.FABRIC
    assert meta.mod_ids == ["example-mod"]
    assert meta.provides == ["example-compat"]
    assert meta.version == "1.2.3"
    assert meta.minecraft_constraint == "~1.21.4"
    assert meta.loader_constraint == ">=0.16.0"
    assert meta.environment.client is SideRequirement.REQUIRED
    assert meta.environment.server is SideRequirement.UNSUPPORTED

    deps_by_id = {d.mod_id: d for d in meta.dependencies}
    assert set(deps_by_id.keys()) == {"fabric-api", "modmenu", "old-mod"}
    assert deps_by_id["fabric-api"].kind is DependencyKind.REQUIRED
    assert deps_by_id["fabric-api"].version_range == ">=0.110.0"
    assert deps_by_id["fabric-api"].origin is MetadataOrigin.JAR_METADATA
    assert deps_by_id["modmenu"].kind is DependencyKind.OPTIONAL
    assert deps_by_id["old-mod"].kind is DependencyKind.INCOMPATIBLE
    assert deps_by_id["old-mod"].version_range == "<2.0.0"

    assert len(meta.embedded_mods) == 1
    assert meta.embedded_mods[0].mod_id == "cloth-basic-math"
    assert meta.embedded_mods[0].version == "0.6.1"


@pytest.mark.asyncio
async def test_remote_zip_falls_back_on_200_ok_and_uses_blob_cache(tmp_path: Path) -> None:
    jar_bytes = _build_jar(
        {
            "quilt.mod.json": json.dumps(
                {
                    "schema_version": 1,
                    "quilt_loader": {
                        "id": "quilt-example",
                        "version": "2.0.0",
                        "provides": [{"id": "fabric-compat", "version": "1.0.0"}],
                        "metadata": {"name": "Quilt Example"},
                        "depends": [
                            {"id": "minecraft", "versions": ">=1.21.4"},
                            {"id": "quilted_fabric_api", "versions": ">=7.0.0"},
                            {"id": "modmenu", "optional": True},
                        ],
                        "breaks": [{"id": "badmod", "versions": "*"}],
                    },
                    "minecraft": {"environment": "*"},
                }
            )
        }
    )

    url = "https://no-range.example.com/quilt-example.jar"
    with respx.mock() as router:
        router.head(url).mock(return_value=httpx.Response(405))
        get_route = router.get(url).mock(return_value=httpx.Response(200, content=jar_bytes))

        async with JarInspector() as inspector:
            meta = await inspector.inspect_url(url)

    assert get_route.call_count == 1
    assert meta.loader is ModLoader.QUILT
    assert meta.mod_ids == ["quilt-example"]
    assert meta.provides == ["fabric-compat"]
    assert meta.minecraft_constraint == ">=1.21.4"
    deps = {d.mod_id: d.kind for d in meta.dependencies}
    assert deps == {
        "quilted_fabric_api": DependencyKind.REQUIRED,
        "modmenu": DependencyKind.OPTIONAL,
        "badmod": DependencyKind.INCOMPATIBLE,
    }

    # Store in BlobCache and verify inspect_url makes zero HTTP requests.
    cache = BlobCache(tmp_path / "cache")
    cache.ensure_dirs()
    tmp_file = cache.tmp_dir / "quilt.jar"
    tmp_file.write_bytes(jar_bytes)
    hashes = FileHashes(sha512=hashlib.sha512(jar_bytes).hexdigest())
    cache.store(tmp_file, hashes)

    with respx.mock(assert_all_called=False) as router:
        unused = router.get("https://never-called.example.com/quilt.jar").mock(
            return_value=httpx.Response(500)
        )
        async with JarInspector(cache=cache) as inspector:
            cached_meta = await inspector.inspect_url(
                "https://never-called.example.com/quilt.jar", hashes=hashes
            )
    assert unused.call_count == 0
    assert cached_meta.mod_ids == ["quilt-example"]


@pytest.mark.asyncio
async def test_parse_neoforge_and_forge_mods_toml_and_jarjar() -> None:
    neoforge_jar = _build_jar(
        {
            "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\nImplementation-Version: 4.2.1\n",
            "META-INF/neoforge.mods.toml": """
modLoader = "javafml"
loaderVersion = "[4,)"
license = "MIT"

[[mods]]
modId = "mekanism"
version = "${file.jarVersion}"
displayName = "Mekanism"

[[dependencies.mekanism]]
modId = "neoforge"
type = "required"
versionRange = "[21.4.0,)"

[[dependencies.mekanism]]
modId = "minecraft"
type = "required"
versionRange = "[1.21.4,1.22)"

[[dependencies.mekanism]]
modId = "jei"
type = "optional"
versionRange = "[19.0,)"

[[dependencies.mekanism]]
modId = "curios"
type = "required"
versionRange = "[9.0,)"

[[dependencies.mekanism]]
modId = "optifine"
type = "incompatible"
versionRange = "*"
""",
            "META-INF/jarjar/metadata.json": json.dumps(
                {
                    "jars": [
                        {
                            "identifier": {"group": "com.example", "artifact": "embedded-lib"},
                            "version": {"artifactVersion": "1.0.5"},
                            "path": "META-INF/jars/embedded-lib-1.0.5.jar",
                        }
                    ]
                }
            ),
        }
    )

    nf_meta = await parse_jar_archive(LocalZipReader(neoforge_jar))
    assert nf_meta.loader is ModLoader.NEOFORGE
    assert nf_meta.mod_ids == ["mekanism"]
    assert nf_meta.version == "4.2.1"
    assert nf_meta.minecraft_constraint == "[1.21.4,1.22)"
    assert nf_meta.loader_constraint == "[21.4.0,)"
    nf_deps = {d.mod_id: (d.kind, d.version_range) for d in nf_meta.dependencies}
    assert nf_deps == {
        "jei": (DependencyKind.OPTIONAL, "[19.0,)"),
        "curios": (DependencyKind.REQUIRED, "[9.0,)"),
        "optifine": (DependencyKind.INCOMPATIBLE, "*"),
    }
    assert len(nf_meta.embedded_mods) == 1
    assert nf_meta.embedded_mods[0].mod_id == "embedded-lib"
    assert nf_meta.embedded_mods[0].version == "1.0.5"

    forge_jar = _build_jar(
        {
            "META-INF/mods.toml": """
modLoader = "javafml"
loaderVersion = "[47,)"
clientSideOnly = true

[[mods]]
modId = "forgeclient"
version = "1.0.0"

[[dependencies.forgeclient]]
modId = "forge"
mandatory = true
versionRange = "[47.1.0,)"

[[dependencies.forgeclient]]
modId = "architectury"
mandatory = true
versionRange = "[9.1.0,)"

[[dependencies.forgeclient]]
modId = "jade"
mandatory = false
versionRange = "*"
"""
        }
    )
    forge_meta = await parse_jar_archive(LocalZipReader(forge_jar))
    assert forge_meta.loader is ModLoader.FORGE
    assert forge_meta.mod_ids == ["forgeclient"]
    assert forge_meta.environment.client is SideRequirement.REQUIRED
    assert forge_meta.environment.server is SideRequirement.UNSUPPORTED
    forge_deps = {d.mod_id: d.kind for d in forge_meta.dependencies}
    assert forge_deps == {
        "architectury": DependencyKind.REQUIRED,
        "jade": DependencyKind.OPTIONAL,
    }
