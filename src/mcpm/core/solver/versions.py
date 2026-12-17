"""Minecraft-aware version parsing and constraint matching (SemVer, Fabric, and Maven ranges)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_MC_PREFIX_RE = re.compile(
    r"^(?:mc\d+(?:\.\d+)*[-_+]|1\.\d+(?:\.\d+)?[-_](?=\d))",
    re.IGNORECASE,
)
_LOADER_SUFFIX_RE = re.compile(
    r"[-_](?:fabric|neoforge|forge|quilt)(?:[-_]\d+(?:\.\d+)*)?$",
    re.IGNORECASE,
)
_CORE_VERSION_RE = re.compile(
    r"^v?(\d+(?:\.\d+)*)(?:[-_.]?([a-zA-Z][0-9a-zA-Z.-]*))?$"
)
_MAVEN_RANGE_RE = re.compile(r"^([\[(])\s*([^,\]]*)\s*(?:,\s*([^,\])]*)\s*)?([\])])$")
_COMPARATOR_RE = re.compile(r"^(>=|<=|!=|==|>|<|=|\^|~)\s*(.+)$")


@total_ordering
@dataclass(frozen=True)
class ModVersion:
    """Normalized, comparable representation of a Minecraft mod version string."""

    raw: str
    release: tuple[int, ...]
    prerelease: tuple[tuple[int, int | str], ...] | None = None

    @classmethod
    def parse(cls, raw: str) -> ModVersion:
        """Parse common Minecraft mod version strings into a comparable ``ModVersion``."""
        text = raw.strip()
        if not text:
            return cls(raw="", release=(0,), prerelease=None)

        # Strip build metadata (e.g. `0.110.0+1.21.4` -> `0.110.0`).
        cleaned = text.split("+", 1)[0].strip()
        # Strip leading `mc1.21.4-` or `1.21.4-` prefixes when followed by a version.
        cleaned = _MC_PREFIX_RE.sub("", cleaned)
        # Strip trailing loader tags like `-fabric` or `-neoforge`.
        cleaned = _LOADER_SUFFIX_RE.sub("", cleaned)

        match = _CORE_VERSION_RE.match(cleaned)
        if match:
            core_str, pre_str = match.group(1), match.group(2)
            release = tuple(int(part) for part in core_str.split("."))
            prerelease = _parse_prerelease(pre_str) if pre_str else None
            return cls(raw=text, release=release, prerelease=prerelease)

        # Fallback: extract numeric tokens anywhere in the string so ordering still works.
        digits = [int(num) for num in re.findall(r"\d+", cleaned)]
        if digits:
            return cls(raw=text, release=tuple(digits), prerelease=None)
        return cls(raw=text, release=(0,), prerelease=((1, text.lower()),))

    def _normalized_release(self, length: int) -> tuple[int, ...]:
        if len(self.release) >= length:
            return self.release
        return self.release + (0,) * (length - len(self.release))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ModVersion):
            return NotImplemented
        max_len = max(len(self.release), len(other.release))
        return (
            self._normalized_release(max_len) == other._normalized_release(max_len)
            and self.prerelease == other.prerelease
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ModVersion):
            return NotImplemented
        max_len = max(len(self.release), len(other.release))
        left_rel = self._normalized_release(max_len)
        right_rel = other._normalized_release(max_len)
        if left_rel != right_rel:
            return left_rel < right_rel
        # A final release (prerelease is None) sorts higher than any prerelease.
        if self.prerelease is None and other.prerelease is None:
            return False
        if self.prerelease is None:
            return False
        if other.prerelease is None:
            return True
        return self.prerelease < other.prerelease


def _parse_prerelease(raw: str) -> tuple[tuple[int, int | str], ...]:
    tokens: list[tuple[int, int | str]] = []
    for part in re.split(r"[.-]", raw.lower()):
        if not part:
            continue
        if part.isdigit():
            tokens.append((0, int(part)))
        else:
            tokens.append((1, part))
    return tuple(tokens)


@dataclass(frozen=True)
class _Clause:
    op: str
    target_raw: str
    target: ModVersion

    def matches(self, version: ModVersion) -> bool:
        if self.op == "*":
            return True
        if self.op in ("=", "=="):
            return version.raw == self.target_raw or version == self.target
        if self.op == "!=":
            return version.raw != self.target_raw and version != self.target
        if self.op == ">":
            return version > self.target
        if self.op == ">=":
            return version >= self.target
        if self.op == "<":
            return version < self.target
        if self.op == "<=":
            return version <= self.target
        return False


class VersionRange:
    """Constraint matcher supporting SemVer/Fabric comparators and Maven/Forge ranges."""

    def __init__(self, raw: str, branches: tuple[tuple[_Clause, ...], ...]) -> None:
        self.raw = raw
        self._branches = branches

    @classmethod
    def parse(cls, spec: str | None) -> VersionRange:
        """Parse a version constraint string into a ``VersionRange``."""
        if spec is None:
            return cls("*", ((_Clause("*", "*", ModVersion.parse("0")),),))
        cleaned = spec.strip()
        if not cleaned or cleaned in ("*", "latest"):
            return cls(cleaned or "*", ((_Clause("*", "*", ModVersion.parse("0")),),))

        or_parts = [part.strip() for part in cleaned.split("||") if part.strip()]
        branches: list[tuple[_Clause, ...]] = []
        for branch_str in or_parts:
            clauses = _parse_and_branch(branch_str)
            branches.append(tuple(clauses))
        return cls(cleaned, tuple(branches))

    def contains(self, version_str: str) -> bool:
        """Return True if ``version_str`` satisfies at least one OR branch."""
        if self.raw in ("*", "", "latest"):
            return True
        parsed = ModVersion.parse(version_str)
        return any(
            all(clause.matches(parsed) for clause in branch)
            for branch in self._branches
        )

    def __str__(self) -> str:
        return self.raw


def _parse_and_branch(branch: str) -> list[_Clause]:
    # Check Maven / Forge bracket range first: `[1.0.0,2.0.0)`, `[1.2.0]`, `[1.0,)`.
    maven_match = _MAVEN_RANGE_RE.match(branch)
    if maven_match:
        left_br, low, high, right_br = maven_match.groups()
        low = (low or "").strip()
        high = (high or "").strip() if high is not None else None

        if high is None:
            # Exact Maven pin `[1.2.0]`
            if not low:
                return [_Clause("*", "*", ModVersion.parse("0"))]
            return [_Clause("==", low, ModVersion.parse(low))]

        clauses: list[_Clause] = []
        if low:
            op = ">=" if left_br == "[" else ">"
            clauses.append(_Clause(op, low, ModVersion.parse(low)))
        if high:
            op = "<=" if right_br == "]" else "<"
            clauses.append(_Clause(op, high, ModVersion.parse(high)))
        return clauses or [_Clause("*", "*", ModVersion.parse("0"))]

    # Split AND-ed comparators separated by commas or whitespace (without splitting
    # between an operator and its operand like `>= 1.0.0`).
    normalized = re.sub(r"(>=|<=|!=|==|>|<|=|\^|~)\s+", r"\1", branch)
    tokens = [tok for tok in re.split(r"[\s,]+", normalized) if tok]
    clauses = []
    for token in tokens:
        clauses.extend(_expand_token(token))
    return clauses


def _expand_token(token: str) -> list[_Clause]:
    if token in ("*", "x", "X", "latest"):
        return [_Clause("*", "*", ModVersion.parse("0"))]

    match = _COMPARATOR_RE.match(token)
    if match:
        op, operand = match.group(1), match.group(2).strip()
        if op == "^":
            return _expand_caret(operand)
        if op == "~":
            return _expand_tilde(operand)
        return [_Clause(op, operand, ModVersion.parse(operand))]

    # Wildcard numeric shorthand like `1.2.*` or `1.x`
    if token.endswith((".*", ".x", ".X")):
        prefix = token.rsplit(".", 1)[0]
        base = ModVersion.parse(prefix)
        parts = list(base.release)
        upper_parts = [*parts[:-1], parts[-1] + 1]
        upper = ModVersion(raw=".".join(str(p) for p in upper_parts), release=tuple(upper_parts))
        return [
            _Clause(">=", prefix, base),
            _Clause("<", upper.raw, upper),
        ]

    # Bare version string means exact match
    return [_Clause("==", token, ModVersion.parse(token))]


def _expand_caret(operand: str) -> list[_Clause]:
    base = ModVersion.parse(operand)
    parts = list(base.release)
    while len(parts) < 3:
        parts.append(0)
    major, minor, patch = parts[0], parts[1], parts[2]
    if major > 0:
        upper_release = (major + 1, 0, 0)
    elif minor > 0:
        upper_release = (0, minor + 1, 0)
    else:
        upper_release = (0, 0, patch + 1)
    upper_str = ".".join(str(p) for p in upper_release)
    return [
        _Clause(">=", operand, base),
        _Clause("<", upper_str, ModVersion(raw=upper_str, release=upper_release)),
    ]


def _expand_tilde(operand: str) -> list[_Clause]:
    base = ModVersion.parse(operand)
    parts = list(base.release)
    upper_release = (parts[0] + 1, 0, 0) if len(parts) == 1 else (parts[0], parts[1] + 1, 0)
    upper_str = ".".join(str(p) for p in upper_release)
    return [
        _Clause(">=", operand, base),
        _Clause("<", upper_str, ModVersion(raw=upper_str, release=upper_release)),
    ]
