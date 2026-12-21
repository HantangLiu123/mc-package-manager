"""CurseForge-compatible MurmurHash2 (32-bit, seed=1, whitespace-stripped) fingerprint."""

from __future__ import annotations

from pathlib import Path

_M = 0x5BD1E995
_R = 24
_SEED = 1
_MASK32 = 0xFFFFFFFF
_WHITESPACE_BYTES = frozenset((9, 10, 13, 32))  # \t, \n, \r, space
_WHITESPACE_TABLE = bytes(_WHITESPACE_BYTES)


def compute_curseforge_murmur2(data: bytes) -> int:
    """Compute CurseForge's 32-bit unsigned MurmurHash2 fingerprint for ``data``.

    CurseForge strips ASCII whitespace bytes (0x09, 0x0A, 0x0D, 0x20) prior to
    hashing with standard 32-bit little-endian MurmurHash2 (seed = 1).
    """
    filtered = data.translate(None, _WHITESPACE_TABLE)
    length = len(filtered)
    h = (_SEED ^ length) & _MASK32

    view = memoryview(filtered)
    num_blocks = length // 4
    for idx in range(0, num_blocks * 4, 4):
        k = (
            view[idx]
            | (view[idx + 1] << 8)
            | (view[idx + 2] << 16)
            | (view[idx + 3] << 24)
        )
        k = (k * _M) & _MASK32
        k ^= k >> _R
        k = (k * _M) & _MASK32

        h = (h * _M) & _MASK32
        h ^= k

    tail_index = num_blocks * 4
    remaining = length - tail_index
    if remaining == 3:
        h ^= view[tail_index + 2] << 16
    if remaining >= 2:
        h ^= view[tail_index + 1] << 8
    if remaining >= 1:
        h ^= view[tail_index]
        h = (h * _M) & _MASK32

    h ^= h >> 13
    h = (h * _M) & _MASK32
    h ^= h >> 15
    return h & _MASK32


def compute_curseforge_murmur2_file(path: Path) -> int:
    """Read a file from disk and compute its CurseForge MurmurHash2 fingerprint."""
    return compute_curseforge_murmur2(path.read_bytes())
