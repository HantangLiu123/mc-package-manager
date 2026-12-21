"""Async streaming mod downloader with SHA-512 verification and blob caching."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Self

import httpx

from mcpm.core.downloader.cache import BlobCache, hash_file, verify_hashes
from mcpm.core.downloader.murmur2 import compute_curseforge_murmur2_file
from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.exceptions import DownloadError, HashMismatchError
from mcpm.core.models.common import FileHashes, InstallSide
from mcpm.core.models.lockfile import LockedPackage, Lockfile
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT


@dataclass
class InstallSummary:
    """Result report returned by ``DownloadManager.install_lockfile()``."""

    installed: list[str] = field(default_factory=list)
    cached: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def total_active(self) -> int:
        return len(self.installed) + len(self.cached)


class DownloadManager:
    """Downloads, verifies, caches, and syncs locked mods into an instance ``mods/`` folder."""

    def __init__(
        self,
        *,
        cache: BlobCache | None = None,
        concurrency: int = 6,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self._cache = cache or BlobCache()
        self._concurrency = max(1, concurrency)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": DEFAULT_USER_AGENT},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )
        self._events: EventSink = event_sink or NullEventSink()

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
        if self._owns_client:
            await self._client.aclose()

    async def install_lockfile(
        self,
        lockfile: Lockfile,
        mods_dir: Path,
        *,
        side: InstallSide | None = None,
        sync: bool = True,
    ) -> InstallSummary:
        """Install all lockfile packages matching ``side`` into ``mods_dir``."""
        target_side = side or lockfile.side
        selected = lockfile.packages_for_side(target_side)
        selected_names = {pkg.name for pkg in selected}
        skipped = [pkg.name for pkg in lockfile.packages if pkg.name not in selected_names]

        mods_dir.mkdir(parents=True, exist_ok=True)
        self._cache.ensure_dirs()

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.DOWNLOAD_STARTED,
                message=f"Installing {len(selected)} mods into {mods_dir}",
                total=len(selected),
            )
        )

        semaphore = asyncio.Semaphore(self._concurrency)
        statuses = await asyncio.gather(
            *(self._install_one(pkg, mods_dir, semaphore) for pkg in selected)
        )

        summary = InstallSummary(skipped=sorted(skipped))
        for pkg_name, from_cache in statuses:
            if from_cache:
                summary.cached.append(pkg_name)
            else:
                summary.installed.append(pkg_name)

        summary.installed.sort()
        summary.cached.sort()

        if sync:
            expected_files = {pkg.filename for pkg in selected}
            for entry in sorted(mods_dir.iterdir()):
                if (
                    entry.is_file()
                    and entry.suffix.lower() == ".jar"
                    and entry.name not in expected_files
                ):
                    entry.unlink()
                    summary.removed.append(entry.name)

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.DOWNLOAD_FINISHED,
                message=(
                    f"Installed {len(summary.installed)} downloaded, "
                    f"{len(summary.cached)} cached, {len(summary.removed)} removed"
                ),
                current=len(selected),
                total=len(selected),
            )
        )
        return summary

    async def _install_one(
        self,
        pkg: LockedPackage,
        mods_dir: Path,
        semaphore: asyncio.Semaphore,
    ) -> tuple[str, bool]:
        """Install a single locked package. Returns ``(pkg.name, served_from_cache)``."""
        dest_path = mods_dir / pkg.filename

        # 1. Fast path: already present in mods_dir and passes hash check.
        if dest_path.is_file() and pkg.hashes.best_hash() is not None:
            existing_hashes = await asyncio.to_thread(hash_file, dest_path)
            if existing_hashes.matches(pkg.hashes) is True:
                await self._events.emit(
                    ProgressEvent(
                        kind=EventKind.DOWNLOAD_PROGRESS,
                        message=f"Verified {pkg.filename}",
                        package=pkg.name,
                        current=pkg.size,
                        total=pkg.size,
                    )
                )
                return pkg.name, True

        # 2. Content-addressable blob cache hit.
        cached_blob = self._cache.lookup(pkg.hashes)
        if cached_blob is not None:
            blob_hashes = await asyncio.to_thread(hash_file, cached_blob)
            if blob_hashes.matches(pkg.hashes) is not False:
                await asyncio.to_thread(self._cache.materialize, cached_blob, dest_path)
                await self._events.emit(
                    ProgressEvent(
                        kind=EventKind.DOWNLOAD_PROGRESS,
                        message=f"Linked from cache: {pkg.filename}",
                        package=pkg.name,
                        current=pkg.size,
                        total=pkg.size,
                    )
                )
                return pkg.name, True
            # Corrupted blob in cache; purge and re-download.
            cached_blob.unlink(missing_ok=True)

        # 3. Stream download with fallback mirrors + cryptographic verification.
        async with semaphore:
            blob_path = await self._download_verified(pkg)
            await asyncio.to_thread(self._cache.materialize, blob_path, dest_path)
            return pkg.name, False

    async def _download_verified(self, pkg: LockedPackage) -> Path:
        last_error: Exception | None = None
        for url in pkg.all_download_urls():
            temp_path = self._cache.tmp_dir / f"{uuid.uuid4().hex}-{pkg.filename}.part"
            try:
                actual_hashes = await self._stream_to_file(str(url), temp_path, pkg)
                verify_hashes(actual_hashes, pkg.hashes, filename=pkg.filename)
                return await asyncio.to_thread(self._cache.store, temp_path, actual_hashes)
            except HashMismatchError as exc:
                temp_path.unlink(missing_ok=True)
                last_error = exc
            except (httpx.HTTPError, OSError) as exc:
                temp_path.unlink(missing_ok=True)
                last_error = DownloadError(
                    f"Failed to download {pkg.filename} from {url}: {exc}"
                )

        if isinstance(last_error, HashMismatchError):
            raise last_error
        if isinstance(last_error, DownloadError):
            raise last_error
        raise DownloadError(f"No download URLs available for {pkg.filename}")

    async def _stream_to_file(
        self,
        url: str,
        temp_path: Path,
        pkg: LockedPackage,
    ) -> FileHashes:
        h_sha512 = hashlib.sha512()
        h_sha256 = hashlib.sha256()
        h_sha1 = hashlib.sha1()
        downloaded = 0

        async with self._client.stream("GET", url) as response:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length") or pkg.size or 0)
            with temp_path.open("wb") as fh:
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    fh.write(chunk)
                    h_sha512.update(chunk)
                    h_sha256.update(chunk)
                    h_sha1.update(chunk)
                    downloaded += len(chunk)
                    await self._events.emit(
                        ProgressEvent(
                            kind=EventKind.DOWNLOAD_PROGRESS,
                            message=f"Downloading {pkg.filename}",
                            package=pkg.name,
                            current=downloaded,
                            total=total or None,
                        )
                    )

        murmur2 = await asyncio.to_thread(compute_curseforge_murmur2_file, temp_path)
        return FileHashes(
            sha512=h_sha512.hexdigest(),
            sha256=h_sha256.hexdigest(),
            sha1=h_sha1.hexdigest(),
            murmur2=murmur2,
        )
