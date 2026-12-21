"""Content-addressable local blob cache and cryptographic hash verification."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

from mcpm.core.downloader.murmur2 import compute_curseforge_murmur2_file
from mcpm.core.exceptions import HashMismatchError
from mcpm.core.models.common import FileHashes

_CHUNK_SIZE = 65_536


def default_cache_dir() -> Path:
    """Return the platform-appropriate default cache directory for mcpm."""
    env_override = os.environ.get("MCPM_CACHE_DIR")
    if env_override:
        return Path(env_override).expanduser()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "mcpm" / "cache"

    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache).expanduser() / "mcpm"

    return Path.home() / ".cache" / "mcpm"


def hash_file(path: Path) -> FileHashes:
    """Compute SHA-512, SHA-256, and SHA-1 digests for a file on disk."""
    h_sha512 = hashlib.sha512()
    h_sha256 = hashlib.sha256()
    h_sha1 = hashlib.sha1()

    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            h_sha512.update(chunk)
            h_sha256.update(chunk)
            h_sha1.update(chunk)

    return FileHashes(
        sha512=h_sha512.hexdigest(),
        sha256=h_sha256.hexdigest(),
        sha1=h_sha1.hexdigest(),
        murmur2=compute_curseforge_murmur2_file(path),
    )


def verify_hashes(actual: FileHashes, expected: FileHashes, *, filename: str) -> None:
    """Verify every digest present in ``expected`` against ``actual``.

    Raises:
        HashMismatchError: If any expected digest differs from the actual file digest.
    """
    for alg in ("sha512", "sha256", "sha1", "murmur2"):
        expected_val = getattr(expected, alg)
        if expected_val is None:
            continue
        actual_val = getattr(actual, alg)
        if actual_val != expected_val:
            raise HashMismatchError(
                filename,
                algorithm=alg,
                expected=str(expected_val),
                actual=str(actual_val) if actual_val is not None else "<missing>",
            )


class BlobCache:
    """Content-addressable artifact store keyed by SHA-512 (falling back to SHA-256/SHA-1)."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or default_cache_dir()).resolve()
        self.blobs_dir = self.root / "blobs"
        self.tmp_dir = self.root / "tmp"

    def ensure_dirs(self) -> None:
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def blob_path(self, algorithm: str, digest: str) -> Path:
        normalized = digest.lower()
        return self.blobs_dir / algorithm / normalized[:2] / normalized

    def lookup(self, hashes: FileHashes) -> Path | None:
        """Return an existing cached blob path matching any digest in ``hashes``."""
        for alg in ("sha512", "sha256", "sha1"):
            digest: str | None = getattr(hashes, alg)
            if digest is None:
                continue
            candidate = self.blob_path(alg, digest)
            if candidate.is_file():
                return candidate
        return None

    def store(self, temp_path: Path, actual_hashes: FileHashes) -> Path:
        """Atomically move a verified temporary file into the content-addressable store."""
        self.ensure_dirs()
        best = actual_hashes.best_hash()
        if best is None:
            msg = "Cannot store blob without at least one computed hash"
            raise ValueError(msg)
        alg, digest = best
        target = self.blob_path(alg, digest)
        target.parent.mkdir(parents=True, exist_ok=True)

        if target.exists():
            temp_path.unlink(missing_ok=True)
            return target

        os.replace(temp_path, target)
        return target

    @staticmethod
    def materialize(blob_path: Path, dest_path: Path) -> None:
        """Place ``blob_path`` at ``dest_path`` via hardlink, falling back to copy."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.exists() or dest_path.is_symlink():
            dest_path.unlink()
        try:
            os.link(blob_path, dest_path)
        except OSError:
            shutil.copy2(blob_path, dest_path)
