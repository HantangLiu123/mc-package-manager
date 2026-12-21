"""Deep ``.jar`` inspection (remote HTTP Range ZIP reader & loader manifest parsers)."""

from mcpm.core.inspector.parsers import JarMetadata, parse_jar_archive
from mcpm.core.inspector.remote_zip import (
    LocalZipReader,
    RemoteZipReader,
    ZipArchiveReader,
    ZipEntryInfo,
)
from mcpm.core.inspector.service import JarInspector

__all__ = [
    "JarInspector",
    "JarMetadata",
    "LocalZipReader",
    "RemoteZipReader",
    "ZipArchiveReader",
    "ZipEntryInfo",
    "parse_jar_archive",
]
