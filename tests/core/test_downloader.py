"""Unit tests for ``BlobCache`` and ``DownloadManager``."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
import respx

from mcpm.core.downloader import BlobCache, DownloadManager
from mcpm.core.exceptions import HashMismatchError
from mcpm.core.models import (
    EnvironmentSupport,
    FileHashes,
    InstallSide,
    LockedPackage,
    Lockfile,
    ModLoader,
    SideRequirement,
    SourceType,
)


def _hashes_for(payload: bytes) -> FileHashes:
    return FileHashes(
        sha512=hashlib.sha512(payload).hexdigest(),
        sha256=hashlib.sha256(payload).hexdigest(),
        sha1=hashlib.sha1(payload).hexdigest(),
    )


def _locked_pkg(
    name: str,
    payload: bytes,
    *,
    url: str = "https://cdn.example.com/mod.jar",
    fallback_urls: list[str] | None = None,
    server_req: SideRequirement = SideRequirement.REQUIRED,
) -> LockedPackage:
    return LockedPackage(
        name=name,
        source=SourceType.MODRINTH,
        project_id=f"id-{name}",
        version_id=f"ver-{name}",
        version="1.0.0",
        filename=f"{name}.jar",
        url=url,
        fallback_urls=fallback_urls or [],
        size=len(payload),
        hashes=_hashes_for(payload),
        environment=EnvironmentSupport(client=SideRequirement.REQUIRED, server=server_req),
        explicit=True,
    )


@pytest.mark.asyncio
async def test_download_cache_sync_and_side_filtering(tmp_path: Path) -> None:
    payload_a = b"PK\x03\x04fake-jar-content-alpha"
    payload_b = b"PK\x03\x04fake-jar-content-client-only"

    lock = Lockfile(
        manifest_hash="0" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.FABRIC,
        packages=[
            _locked_pkg("fabric-api", payload_a, url="https://cdn.example.com/fabric-api.jar"),
            _locked_pkg(
                "sodium",
                payload_b,
                url="https://cdn.example.com/sodium.jar",
                server_req=SideRequirement.UNSUPPORTED,
            ),
        ],
    )

    cache = BlobCache(tmp_path / "cache")
    mods_dir = tmp_path / "instance" / "mods"
    mods_dir.mkdir(parents=True)
    stale_jar = mods_dir / "old-removed-mod.jar"
    stale_jar.write_bytes(b"stale")

    with respx.mock() as router:
        route_a = router.get("https://cdn.example.com/fabric-api.jar").mock(
            return_value=httpx.Response(200, content=payload_a)
        )
        route_b = router.get("https://cdn.example.com/sodium.jar").mock(
            return_value=httpx.Response(200, content=payload_b)
        )

        async with DownloadManager(cache=cache) as manager:
            # First install (client): downloads both and prunes stale jar.
            summary1 = await manager.install_lockfile(lock, mods_dir, side=InstallSide.CLIENT)
            assert summary1.installed == ["fabric-api", "sodium"]
            assert summary1.cached == []
            assert summary1.removed == ["old-removed-mod.jar"]
            assert not stale_jar.exists()
            assert (mods_dir / "fabric-api.jar").read_bytes() == payload_a

            # Second install into a fresh instance folder: served 100% from BlobCache!
            mods_dir_2 = tmp_path / "instance2" / "mods"
            summary2 = await manager.install_lockfile(lock, mods_dir_2, side=InstallSide.CLIENT)
            assert summary2.installed == []
            assert summary2.cached == ["fabric-api", "sodium"]
            assert route_a.call_count == 1
            assert route_b.call_count == 1

            # Server install skips client-only sodium.
            server_mods = tmp_path / "server" / "mods"
            summary3 = await manager.install_lockfile(lock, server_mods, side=InstallSide.SERVER)
            assert summary3.cached == ["fabric-api"]
            assert summary3.skipped == ["sodium"]
            assert not (server_mods / "sodium.jar").exists()


@pytest.mark.asyncio
async def test_download_fallback_mirror_and_hash_mismatch(tmp_path: Path) -> None:
    good_payload = b"PK\x03\x04valid-jar"
    other_expected_payload = b"PK\x03\x04expected-different-jar"
    bad_payload = b"PK\x03\x04corrupted-jar"

    pkg_with_mirror = _locked_pkg(
        "mirrored",
        good_payload,
        url="https://primary.example.com/mod.jar",
        fallback_urls=["https://mirror.example.com/mod.jar"],
    )
    pkg_corrupt = _locked_pkg(
        "corrupt", other_expected_payload, url="https://bad.example.com/mod.jar"
    )

    cache = BlobCache(tmp_path / "cache")
    mods_dir = tmp_path / "mods"

    with respx.mock() as router:
        router.get("https://primary.example.com/mod.jar").mock(return_value=httpx.Response(503))
        router.get("https://mirror.example.com/mod.jar").mock(
            return_value=httpx.Response(200, content=good_payload)
        )
        router.get("https://bad.example.com/mod.jar").mock(
            return_value=httpx.Response(200, content=bad_payload)
        )

        async with DownloadManager(cache=cache) as manager:
            lock_ok = Lockfile(
                manifest_hash="0" * 64,
                minecraft_version="1.21.4",
                loader=ModLoader.FABRIC,
                packages=[pkg_with_mirror],
            )
            summary = await manager.install_lockfile(lock_ok, mods_dir)
            assert summary.installed == ["mirrored"]

            lock_bad = Lockfile(
                manifest_hash="0" * 64,
                minecraft_version="1.21.4",
                loader=ModLoader.FABRIC,
                packages=[pkg_corrupt],
            )
            with pytest.raises(HashMismatchError):
                await manager.install_lockfile(lock_bad, mods_dir)
