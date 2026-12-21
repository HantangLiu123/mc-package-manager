"""High-level ``JarInspector`` service combining local cache, HTTP Range reading, and parsing."""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import Self

import httpx

from mcpm.core.downloader.cache import BlobCache
from mcpm.core.events import EventKind, EventSink, NullEventSink, ProgressEvent
from mcpm.core.inspector.parsers import JarMetadata, parse_jar_archive
from mcpm.core.inspector.remote_zip import LocalZipReader, RemoteZipReader
from mcpm.core.models.common import EnvironmentSupport, FileHashes, SideRequirement
from mcpm.core.models.package import DependencySpec, EmbeddedMod, PackageRelease
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT


class JarInspector:
    """Inspects local and remote ``.jar`` archives to extract mod manifests and Jar-in-Jar info."""

    def __init__(
        self,
        *,
        cache: BlobCache | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
        event_sink: EventSink | None = None,
        inspect_nested_jars: bool = True,
        max_nested_jar_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        self._cache = cache
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": DEFAULT_USER_AGENT},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )
        self._events: EventSink = event_sink or NullEventSink()
        self._inspect_nested_jars = inspect_nested_jars
        self._max_nested_jar_bytes = max_nested_jar_bytes
        self._memo: dict[str, JarMetadata] = {}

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

    async def inspect_local(self, path: Path) -> JarMetadata:
        """Inspect a local ``.jar`` file on disk."""
        resolved = path.resolve()
        cache_key = f"file:{resolved}"
        if cache_key in self._memo:
            return self._memo[cache_key]

        await self._events.emit(
            ProgressEvent(
                kind=EventKind.INSPECT_STARTED,
                message=f"Inspecting local archive {resolved.name}",
            )
        )
        metadata = await parse_jar_archive(
            LocalZipReader(resolved),
            inspect_nested_jars=self._inspect_nested_jars,
            max_nested_jar_bytes=self._max_nested_jar_bytes,
        )
        self._memo[cache_key] = metadata
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.INSPECT_FINISHED,
                message=(
                    f"Inspected {resolved.name}: "
                    f"mod_ids={metadata.mod_ids}, deps={len(metadata.dependencies)}"
                ),
            )
        )
        return metadata

    async def inspect_bytes(self, data: bytes) -> JarMetadata:
        """Inspect an in-memory ``.jar`` payload."""
        return await parse_jar_archive(
            LocalZipReader(data),
            inspect_nested_jars=self._inspect_nested_jars,
            max_nested_jar_bytes=self._max_nested_jar_bytes,
        )

    async def inspect_url(
        self,
        url: str,
        *,
        hashes: FileHashes | None = None,
        known_size: int | None = None,
    ) -> JarMetadata:
        """Inspect a remote ``.jar`` archive, preferring ``BlobCache`` then HTTP Range requests."""
        memo_key = _memo_key(url, hashes)
        if memo_key in self._memo:
            return self._memo[memo_key]

        # 1. Zero-network fast path if the blob is already cached locally.
        if self._cache is not None and hashes is not None:
            cached_blob = self._cache.lookup(hashes)
            if cached_blob is not None:
                metadata = await self.inspect_local(cached_blob)
                self._memo[memo_key] = metadata
                return metadata

        # 2. Remote ZIP inspection via HTTP Range requests (with full fallback).
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.INSPECT_STARTED,
                message=f"Inspecting remote archive {url}",
            )
        )
        reader = RemoteZipReader(self._client, url, known_size=known_size)
        metadata = await parse_jar_archive(
            reader,
            inspect_nested_jars=self._inspect_nested_jars,
            max_nested_jar_bytes=self._max_nested_jar_bytes,
        )
        self._memo[memo_key] = metadata
        await self._events.emit(
            ProgressEvent(
                kind=EventKind.INSPECT_FINISHED,
                message=(
                    f"Inspected remote archive ({reader.bytes_fetched:,} bytes fetched): "
                    f"mod_ids={metadata.mod_ids}, deps={len(metadata.dependencies)}"
                ),
            )
        )
        return metadata

    async def enrich_release(
        self, release: PackageRelease
    ) -> tuple[PackageRelease, JarMetadata | None]:
        """Enrich a ``PackageRelease`` with metadata parsed from its primary ``.jar`` archive."""
        primary = release.primary_file
        if primary is None:
            return release, None

        memo_key = _memo_key(str(primary.url), primary.hashes)
        if release.metadata_inspected:
            return release, self._memo.get(memo_key)

        metadata = await self.inspect_url(
            str(primary.url),
            hashes=primary.hashes,
            known_size=primary.size or None,
        )
        enriched = _apply_jar_metadata_to_release(release, metadata)
        return enriched, metadata


def _memo_key(url: str, hashes: FileHashes | None) -> str:
    if hashes is not None:
        best = hashes.best_hash()
        if best is not None:
            return f"{best[0]}:{best[1]}"
    return f"url:{url}"


def _apply_jar_metadata_to_release(
    release: PackageRelease, metadata: JarMetadata
) -> PackageRelease:
    mod_ids = list(dict.fromkeys([*release.mod_ids, *metadata.mod_ids]))
    provides = list(dict.fromkeys([*release.provides, *metadata.provides]))

    embedded_by_id: dict[str, EmbeddedMod] = {e.mod_id: e for e in release.embedded_mods}
    for emb in metadata.embedded_mods:
        embedded_by_id.setdefault(emb.mod_id, emb)

    env = EnvironmentSupport(
        client=(
            release.environment.client
            if release.environment.client is not SideRequirement.UNKNOWN
            else metadata.environment.client
        ),
        server=(
            release.environment.server
            if release.environment.server is not SideRequirement.UNKNOWN
            else metadata.environment.server
        ),
    )

    # Keep all existing platform dependencies and append JAR-discovered dependencies.
    dependencies: list[DependencySpec] = list(release.dependencies)
    existing_mod_id_keys = {
        (dep.mod_id.lower(), dep.kind, dep.version_range)
        for dep in dependencies
        if dep.mod_id is not None
    }
    for jar_dep in metadata.dependencies:
        if jar_dep.mod_id is None:
            continue
        key = (jar_dep.mod_id.lower(), jar_dep.kind, jar_dep.version_range)
        if key not in existing_mod_id_keys:
            existing_mod_id_keys.add(key)
            dependencies.append(jar_dep)

    return release.model_copy(
        update={
            "mod_ids": mod_ids,
            "provides": provides,
            "embedded_mods": sorted(embedded_by_id.values(), key=lambda e: e.mod_id),
            "environment": env,
            "dependencies": dependencies,
            "metadata_inspected": True,
        }
    )
