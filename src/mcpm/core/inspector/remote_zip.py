"""Async local and HTTP Range ZIP archive readers for deep ``.jar`` inspection.

``RemoteZipReader`` reads only the ZIP End-of-Central-Directory (EOCD), the
Central Directory, and the specific manifest entries requested (e.g.
``fabric.mod.json``, ``META-INF/mods.toml``) via HTTP ``Range`` requests,
avoiding full archive downloads whenever the origin supports byte ranges.
"""

from __future__ import annotations

import asyncio
import io
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

import httpx

from mcpm.core.exceptions import InspectionError

_EOCD_SIGNATURE = b"PK\x05\x06"
_ZIP64_EOCD_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_CD_ENTRY_SIG = b"PK\x01\x02"
_LOCAL_HEADER_SIG = b"PK\x03\x04"

_MAX_TAIL_READ = 65_557  # 22-byte EOCD + 65,535-byte max ZIP comment
_LOCAL_HEADER_FIXED_SIZE = 30
_LOCAL_HEADER_EXTRA_PREFETCH = 512


@dataclass(frozen=True)
class ZipEntryInfo:
    """Central directory metadata for a single file inside a ZIP/JAR archive."""

    name: str
    compress_type: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int


@runtime_checkable
class ZipArchiveReader(Protocol):
    """Minimal async interface for listing and reading entries in a ZIP/JAR archive."""

    async def list_entries(self) -> list[str]:
        """Return all member paths in the archive."""
        ...

    async def entry_size(self, name: str) -> int | None:
        """Return the uncompressed size of ``name``, or ``None`` if absent."""
        ...

    async def read_entry(self, name: str) -> bytes:
        """Read and decompress the full bytes of member ``name``."""
        ...


class LocalZipReader:
    """``ZipArchiveReader`` backed by a local ``.jar`` path or in-memory bytes."""

    def __init__(self, source: Path | bytes) -> None:
        self._source = source

    def _open(self) -> zipfile.ZipFile:
        try:
            if isinstance(self._source, bytes):
                return zipfile.ZipFile(io.BytesIO(self._source), "r")
            return zipfile.ZipFile(self._source, "r")
        except (OSError, zipfile.BadZipFile) as exc:
            raise InspectionError(f"Could not open ZIP/JAR archive: {exc}") from exc

    async def list_entries(self) -> list[str]:
        def _list() -> list[str]:
            with self._open() as zf:
                return zf.namelist()

        return await asyncio.to_thread(_list)

    async def entry_size(self, name: str) -> int | None:
        def _size() -> int | None:
            with self._open() as zf:
                try:
                    return zf.getinfo(name).file_size
                except KeyError:
                    return None

        return await asyncio.to_thread(_size)

    async def read_entry(self, name: str) -> bytes:
        def _read() -> bytes:
            with self._open() as zf:
                try:
                    return zf.read(name)
                except (KeyError, zipfile.BadZipFile, RuntimeError) as exc:
                    raise InspectionError(
                        f"Could not read entry {name!r} from archive: {exc}"
                    ) from exc

        return await asyncio.to_thread(_read)


class RemoteZipReader:
    """``ZipArchiveReader`` using HTTP ``Range`` requests to read remote ``.jar`` files.

    If the remote server does not support ``Range`` requests (responds with
    ``200 OK`` instead of ``206 Partial Content`` or omits ``Content-Length``),
    it transparently falls back to an in-memory ``LocalZipReader``.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        known_size: int | None = None,
        max_fallback_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        self._client = client
        self._url = url
        self._known_size = known_size
        self._max_fallback_bytes = max_fallback_bytes

        self._initialized = False
        self._entries: dict[str, ZipEntryInfo] = {}
        self._fallback_reader: LocalZipReader | None = None
        self.range_requests_made: int = 0
        self.bytes_fetched: int = 0

    async def list_entries(self) -> list[str]:
        await self._ensure_index()
        if self._fallback_reader is not None:
            return await self._fallback_reader.list_entries()
        return list(self._entries.keys())

    async def entry_size(self, name: str) -> int | None:
        await self._ensure_index()
        if self._fallback_reader is not None:
            return await self._fallback_reader.entry_size(name)
        info = self._entries.get(name)
        return info.uncompressed_size if info is not None else None

    async def read_entry(self, name: str) -> bytes:
        await self._ensure_index()
        if self._fallback_reader is not None:
            return await self._fallback_reader.read_entry(name)

        info = self._entries.get(name)
        if info is None:
            raise InspectionError(f"Entry {name!r} not found in remote archive {self._url}")

        # Fetch local file header + compressed payload in a single Range request.
        # Add generous padding for variable filename/extra field lengths.
        extra_pad = len(info.name.encode("utf-8")) + _LOCAL_HEADER_EXTRA_PREFETCH
        fetch_end = (
            info.local_header_offset
            + _LOCAL_HEADER_FIXED_SIZE
            + extra_pad
            + info.compressed_size
            - 1
        )
        if self._known_size is not None:
            fetch_end = min(fetch_end, self._known_size - 1)

        chunk = await self._fetch_range_strict(info.local_header_offset, fetch_end)
        if len(chunk) < _LOCAL_HEADER_FIXED_SIZE or chunk[:4] != _LOCAL_HEADER_SIG:
            raise InspectionError(f"Invalid ZIP local header for {name!r} in {self._url}")

        fname_len, extra_len = struct.unpack_from("<HH", chunk, 26)
        data_start = _LOCAL_HEADER_FIXED_SIZE + fname_len + extra_len
        data_end = data_start + info.compressed_size

        if data_end > len(chunk):
            # Local extra field exceeded prefetch estimate; fetch exact payload slice.
            abs_start = info.local_header_offset + data_start
            abs_end = abs_start + info.compressed_size - 1
            compressed_data = await self._fetch_range_strict(abs_start, abs_end)
        else:
            compressed_data = chunk[data_start:data_end]

        return _decompress_entry(compressed_data, info)

    async def _ensure_index(self) -> None:
        if self._initialized:
            return
        self._initialized = True

        file_size = self._known_size
        if file_size is None or file_size <= 0:
            file_size = await self._probe_size()

        if file_size is None or file_size <= 0:
            await self._load_full_fallback()
            return

        self._known_size = file_size
        tail_len = min(file_size, _MAX_TAIL_READ)
        tail_start = file_size - tail_len
        tail_bytes, full_body = await self._fetch_range(tail_start, file_size - 1)

        if full_body is not None:
            # Origin ignored Range header and sent the whole file (200 OK).
            self._fallback_reader = LocalZipReader(full_body)
            return

        cd_offset, cd_size = _parse_eocd(tail_bytes, tail_start)
        if cd_offset >= tail_start and (cd_offset + cd_size) <= file_size:
            rel_start = cd_offset - tail_start
            cd_bytes = tail_bytes[rel_start : rel_start + cd_size]
        else:
            cd_bytes = await self._fetch_range_strict(cd_offset, cd_offset + cd_size - 1)

        self._entries = _parse_central_directory(cd_bytes)

    async def _probe_size(self) -> int | None:
        try:
            response = await self._client.head(self._url)
        except httpx.HTTPError as exc:
            raise InspectionError(f"HEAD failed for {self._url}: {exc}") from exc

        if response.status_code >= 400:
            # Some origins reject HEAD (405/403) while supporting GET/Range; try fallback.
            return None

        length_hdr = response.headers.get("Content-Length")
        if length_hdr and length_hdr.isdigit():
            return int(length_hdr)
        return None

    async def _fetch_range(self, start: int, end: int) -> tuple[bytes, bytes | None]:
        """Fetch inclusive byte range ``[start, end]``.

        Returns ``(range_bytes, None)`` on ``206 Partial Content``, or
        ``(b"", full_body)`` if the server ignores Range and returns ``200 OK``.
        """
        headers = {"Range": f"bytes={start}-{end}"}
        try:
            response = await self._client.get(self._url, headers=headers)
        except httpx.HTTPError as exc:
            raise InspectionError(f"HTTP Range request failed for {self._url}: {exc}") from exc

        if response.status_code == 206:
            self.range_requests_made += 1
            self.bytes_fetched += len(response.content)
            return response.content, None
        if response.status_code == 200:
            self.bytes_fetched += len(response.content)
            return b"", response.content
        raise InspectionError(
            f"Unexpected HTTP {response.status_code} while inspecting {self._url}"
        )

    async def _fetch_range_strict(self, start: int, end: int) -> bytes:
        data, full_body = await self._fetch_range(start, end)
        if full_body is not None:
            self._fallback_reader = LocalZipReader(full_body)
            return full_body[start : end + 1]
        return data

    async def _load_full_fallback(self) -> None:
        try:
            async with self._client.stream("GET", self._url) as response:
                response.raise_for_status()
                buf = bytearray()
                async for chunk in response.aiter_bytes(65_536):
                    buf.extend(chunk)
                    if len(buf) > self._max_fallback_bytes:
                        raise InspectionError(
                            f"Remote archive {self._url} exceeded fallback inspection limit "
                            f"({self._max_fallback_bytes} bytes)"
                        )
                self.bytes_fetched += len(buf)
                self._fallback_reader = LocalZipReader(bytes(buf))
        except httpx.HTTPError as exc:
            raise InspectionError(f"Could not download {self._url} for inspection: {exc}") from exc


def _parse_eocd(tail: bytes, tail_start: int) -> tuple[int, int]:
    """Locate the ZIP End of Central Directory and return ``(cd_offset, cd_size)``."""
    eocd_pos = tail.rfind(_EOCD_SIGNATURE)
    if eocd_pos < 0 or eocd_pos + 22 > len(tail):
        raise InspectionError("Could not find ZIP End-of-Central-Directory record")

    cd_size, cd_offset = struct.unpack_from("<II", tail, eocd_pos + 12)
    if cd_size != 0xFFFFFFFF and cd_offset != 0xFFFFFFFF:
        return cd_offset, cd_size

    # Handle ZIP64 EOCD if standard 32-bit fields overflowed.
    loc_pos = eocd_pos - 20
    if loc_pos >= 0 and tail[loc_pos : loc_pos + 4] == _ZIP64_EOCD_LOCATOR_SIG:
        (zip64_eocd_offset,) = struct.unpack_from("<Q", tail, loc_pos + 8)
        rel_z64 = zip64_eocd_offset - tail_start
        if (
            rel_z64 >= 0
            and rel_z64 + 56 <= len(tail)
            and tail[rel_z64 : rel_z64 + 4] == _ZIP64_EOCD_SIG
        ):
            z64_cd_size, z64_cd_offset = struct.unpack_from("<QQ", tail, rel_z64 + 40)
            return z64_cd_offset, z64_cd_size

    raise InspectionError("Unsupported or truncated ZIP64 End-of-Central-Directory record")


def _parse_central_directory(cd_bytes: bytes) -> dict[str, ZipEntryInfo]:
    """Parse ZIP Central Directory entries into a dict keyed by archive member path."""
    entries: dict[str, ZipEntryInfo] = {}
    pos = 0
    total = len(cd_bytes)

    while pos + 46 <= total:
        if cd_bytes[pos : pos + 4] != _CD_ENTRY_SIG:
            break
        (
            compress_type,
            _mod_time,
            _mod_date,
            _crc32,
            compressed_size,
            uncompressed_size,
            fname_len,
            extra_len,
            comment_len,
            _disk_start,
            _internal_attr,
            _external_attr,
            local_header_offset,
        ) = struct.unpack_from("<HHHIIIHHHHHII", cd_bytes, pos + 10)

        name_start = pos + 46
        name_end = name_start + fname_len
        extra_end = name_end + extra_len
        next_pos = extra_end + comment_len
        if next_pos > total:
            break

        name = cd_bytes[name_start:name_end].decode("utf-8", errors="replace")
        extra = cd_bytes[name_end:extra_end]

        if (
            compressed_size == 0xFFFFFFFF
            or uncompressed_size == 0xFFFFFFFF
            or local_header_offset == 0xFFFFFFFF
        ):
            uncompressed_size, compressed_size, local_header_offset = _parse_zip64_extra(
                extra, uncompressed_size, compressed_size, local_header_offset
            )

        entries[name] = ZipEntryInfo(
            name=name,
            compress_type=compress_type,
            compressed_size=compressed_size,
            uncompressed_size=uncompressed_size,
            local_header_offset=local_header_offset,
        )
        pos = next_pos

    return entries


def _parse_zip64_extra(
    extra: bytes,
    uncompressed_size: int,
    compressed_size: int,
    local_header_offset: int,
) -> tuple[int, int, int]:
    pos = 0
    while pos + 4 <= len(extra):
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        block = extra[pos : pos + data_size]
        pos += data_size
        if header_id == 0x0001:
            offset = 0
            if uncompressed_size == 0xFFFFFFFF and offset + 8 <= len(block):
                (uncompressed_size,) = struct.unpack_from("<Q", block, offset)
                offset += 8
            if compressed_size == 0xFFFFFFFF and offset + 8 <= len(block):
                (compressed_size,) = struct.unpack_from("<Q", block, offset)
                offset += 8
            if local_header_offset == 0xFFFFFFFF and offset + 8 <= len(block):
                (local_header_offset,) = struct.unpack_from("<Q", block, offset)
            break
    return uncompressed_size, compressed_size, local_header_offset


def _decompress_entry(compressed: bytes, info: ZipEntryInfo) -> bytes:
    if info.compress_type == zipfile.ZIP_STORED:
        return compressed
    if info.compress_type == zipfile.ZIP_DEFLATED:
        try:
            return zlib.decompress(compressed, -zlib.MAX_WBITS)
        except zlib.error as exc:
            raise InspectionError(f"Failed to inflate entry {info.name!r}: {exc}") from exc
    raise InspectionError(
        f"Unsupported ZIP compression method {info.compress_type} for {info.name!r}"
    )
