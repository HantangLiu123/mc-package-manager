"""Async streaming downloader, content-addressable cache, and hash verification."""

from mcpm.core.downloader.cache import BlobCache, default_cache_dir, hash_file, verify_hashes
from mcpm.core.downloader.manager import DownloadManager, InstallSummary
from mcpm.core.downloader.murmur2 import (
    compute_curseforge_murmur2,
    compute_curseforge_murmur2_file,
)

__all__ = [
    "BlobCache",
    "DownloadManager",
    "InstallSummary",
    "compute_curseforge_murmur2",
    "compute_curseforge_murmur2_file",
    "default_cache_dir",
    "hash_file",
    "verify_hashes",
]
