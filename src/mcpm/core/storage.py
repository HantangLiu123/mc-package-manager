"""Persistence helpers for ``modlist.toml`` and deterministic ``mods.lock`` files."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import tomlkit
from pydantic import ValidationError

from mcpm.core.exceptions import LockfileError, ManifestError
from mcpm.core.models.common import InstallSide, ReleaseChannel, SourceType
from mcpm.core.models.lockfile import LockedLoader, LockedPackage, Lockfile
from mcpm.core.models.manifest import ModEntry, ModManifest

DEFAULT_MANIFEST_NAME = "modlist.toml"
DEFAULT_LOCKFILE_NAME = "mods.lock"


def compute_manifest_hash(manifest: ModManifest) -> str:
    """Compute a stable SHA-256 digest of a manifest's semantic contents."""
    canonical = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_manifest(path: Path) -> ModManifest:
    """Read and validate a ``modlist.toml`` file using stdlib ``tomllib``."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"Could not read manifest at {path}: {exc}") from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"Invalid TOML syntax in {path}: {exc}") from exc

    try:
        return ModManifest.model_validate(data)
    except ValidationError as exc:
        raise ManifestError(f"Invalid manifest schema in {path}:\n{exc}") from exc


def save_manifest(manifest: ModManifest, path: Path) -> None:
    """Write a ``ModManifest`` to ``path`` as formatted TOML."""
    doc = tomlkit.document()
    doc.add(tomlkit.comment("Declarative Minecraft mod manifest managed by mcpm."))
    doc.add(tomlkit.nl())
    doc["schema_version"] = manifest.schema_version

    instance_tbl = tomlkit.table()
    instance_tbl["name"] = manifest.instance.name
    instance_tbl["minecraft_version"] = manifest.instance.minecraft_version
    instance_tbl["loader"] = manifest.instance.loader.value
    if manifest.instance.loader_version is not None:
        instance_tbl["loader_version"] = manifest.instance.loader_version
    instance_tbl["side"] = manifest.instance.side.value
    if not manifest.instance.manage_loader:
        instance_tbl["manage_loader"] = False
    doc["instance"] = instance_tbl

    sources_tbl = tomlkit.table()
    sources_tbl["order"] = [s.value for s in manifest.sources.order]
    sources_tbl["allow_channels"] = [c.value for c in manifest.sources.allow_channels]
    doc["sources"] = sources_tbl

    mods_tbl = tomlkit.table()
    for mod_name in sorted(manifest.mods):
        mods_tbl[mod_name] = _mod_entry_to_tomlkit(manifest.mods[mod_name])
    doc["mods"] = mods_tbl

    if manifest.overrides:
        overrides_tbl = tomlkit.table()
        for key in sorted(manifest.overrides):
            overrides_tbl[key] = manifest.overrides[key]
        doc["overrides"] = overrides_tbl

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomlkit.dumps(doc), encoding="utf-8")


def upsert_mod_in_manifest(path: Path, name: str, entry: ModEntry) -> ModManifest:
    """Insert or update a mod entry in ``modlist.toml`` while preserving user comments."""
    try:
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"Could not read manifest at {path}: {exc}") from exc
    except Exception as exc:
        raise ManifestError(f"Could not parse manifest at {path}: {exc}") from exc

    if "mods" not in doc:
        doc["mods"] = tomlkit.table()

    mods_section = doc["mods"]
    if not isinstance(mods_section, dict):
        raise ManifestError(f"Expected [mods] table in {path}")

    mods_section[name] = _mod_entry_to_tomlkit(entry)

    try:
        validated = ModManifest.model_validate(doc.unwrap())
    except ValidationError as exc:
        raise ManifestError(f"Updated manifest failed validation:\n{exc}") from exc

    path.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return validated


def remove_mod_from_manifest(path: Path, name: str) -> ModManifest:
    """Remove a mod entry from ``modlist.toml`` while preserving user comments."""
    try:
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"Could not read manifest at {path}: {exc}") from exc
    except Exception as exc:
        raise ManifestError(f"Could not parse manifest at {path}: {exc}") from exc

    mods_section = doc.get("mods")
    if isinstance(mods_section, dict) and name in mods_section:
        del mods_section[name]
    else:
        raise ManifestError(f"Mod {name!r} is not present in {path}")

    try:
        validated = ModManifest.model_validate(doc.unwrap())
    except ValidationError as exc:
        raise ManifestError(f"Updated manifest failed validation:\n{exc}") from exc

    path.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return validated


def load_lockfile(path: Path) -> Lockfile:
    """Read and validate a ``mods.lock`` file using stdlib ``tomllib``."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LockfileError(f"Could not read lockfile at {path}: {exc}") from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise LockfileError(f"Invalid TOML syntax in {path}: {exc}") from exc

    try:
        return Lockfile.model_validate(data)
    except ValidationError as exc:
        raise LockfileError(f"Invalid lockfile schema in {path}:\n{exc}") from exc


def save_lockfile(lockfile: Lockfile, path: Path) -> None:
    """Canonicalize and serialize a ``Lockfile`` to deterministic TOML."""
    canonical = lockfile.canonicalized()
    doc = tomlkit.document()
    doc.add(tomlkit.comment("Automatically generated by mcpm — do not edit manually."))
    doc.add(tomlkit.nl())
    doc["lock_version"] = canonical.lock_version
    doc["generated_at"] = canonical.generated_at.isoformat()
    doc["manifest_hash"] = canonical.manifest_hash
    doc["minecraft_version"] = canonical.minecraft_version
    doc["loader"] = canonical.loader.value
    if canonical.loader_version is not None:
        doc["loader_version"] = canonical.loader_version
    doc["side"] = canonical.side.value
    if canonical.loader_artifact is not None:
        doc["loader_artifact"] = _locked_loader_to_tomlkit(canonical.loader_artifact)

    if canonical.packages:
        packages_aot = tomlkit.aot()
        for pkg in canonical.packages:
            packages_aot.append(_locked_package_to_tomlkit(pkg))
        doc["packages"] = packages_aot

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomlkit.dumps(doc), encoding="utf-8")


def _mod_entry_to_tomlkit(entry: ModEntry) -> Any:
    tbl = tomlkit.inline_table()
    if entry.source is not None:
        tbl["source"] = entry.source.value
    if entry.id is not None:
        tbl["id"] = entry.id
    if entry.slug is not None:
        tbl["slug"] = entry.slug
    if entry.url is not None:
        tbl["url"] = str(entry.url)
    if entry.version != "*" or not tbl:
        tbl["version"] = entry.version
    if entry.channel is not None:
        tbl["channel"] = entry.channel.value
    if entry.side is not None:
        tbl["side"] = entry.side.value
    if entry.pinned:
        tbl["pinned"] = True
    if entry.optional:
        tbl["optional"] = True
    if not entry.enabled:
        tbl["enabled"] = False
    return tbl


def _locked_loader_to_tomlkit(loader_artifact: LockedLoader) -> Any:
    tbl = tomlkit.table()
    tbl["loader"] = loader_artifact.loader.value
    tbl["version"] = loader_artifact.version
    tbl["minecraft_version"] = loader_artifact.minecraft_version
    tbl["side"] = loader_artifact.side.value
    tbl["artifact_kind"] = loader_artifact.artifact_kind
    tbl["filename"] = loader_artifact.filename
    tbl["url"] = str(loader_artifact.url)
    if loader_artifact.installer_version is not None:
        tbl["installer_version"] = loader_artifact.installer_version
    if loader_artifact.profile_id is not None:
        tbl["profile_id"] = loader_artifact.profile_id

    hashes_tbl = tomlkit.inline_table()
    if loader_artifact.hashes.sha512 is not None:
        hashes_tbl["sha512"] = loader_artifact.hashes.sha512
    if loader_artifact.hashes.sha256 is not None:
        hashes_tbl["sha256"] = loader_artifact.hashes.sha256
    if loader_artifact.hashes.sha1 is not None:
        hashes_tbl["sha1"] = loader_artifact.hashes.sha1
    if loader_artifact.hashes.murmur2 is not None:
        hashes_tbl["murmur2"] = loader_artifact.hashes.murmur2
    if hashes_tbl:
        tbl["hashes"] = hashes_tbl
    return tbl


def _locked_package_to_tomlkit(pkg: LockedPackage) -> Any:
    tbl = tomlkit.table()
    tbl["name"] = pkg.name
    if pkg.mod_ids:
        tbl["mod_ids"] = pkg.mod_ids
    if pkg.provides:
        tbl["provides"] = pkg.provides
    tbl["source"] = pkg.source.value
    tbl["project_id"] = pkg.project_id
    tbl["version_id"] = pkg.version_id
    tbl["version"] = pkg.version
    tbl["filename"] = pkg.filename
    tbl["url"] = str(pkg.url)
    if pkg.fallback_urls:
        tbl["fallback_urls"] = [str(u) for u in pkg.fallback_urls]
    tbl["size"] = pkg.size
    tbl["explicit"] = pkg.explicit

    hashes_tbl = tomlkit.inline_table()
    if pkg.hashes.sha512 is not None:
        hashes_tbl["sha512"] = pkg.hashes.sha512
    if pkg.hashes.sha256 is not None:
        hashes_tbl["sha256"] = pkg.hashes.sha256
    if pkg.hashes.sha1 is not None:
        hashes_tbl["sha1"] = pkg.hashes.sha1
    if pkg.hashes.murmur2 is not None:
        hashes_tbl["murmur2"] = pkg.hashes.murmur2
    tbl["hashes"] = hashes_tbl

    env_tbl = tomlkit.inline_table()
    env_tbl["client"] = pkg.environment.client.value
    env_tbl["server"] = pkg.environment.server.value
    tbl["environment"] = env_tbl

    if pkg.dependencies:
        deps_arr = tomlkit.array()
        for dep in pkg.dependencies:
            dep_tbl = tomlkit.inline_table()
            dep_tbl["name"] = dep.name
            dep_tbl["kind"] = dep.kind.value
            deps_arr.append(dep_tbl)
        tbl["dependencies"] = deps_arr

    if pkg.embedded_mods:
        emb_arr = tomlkit.array()
        for emb in pkg.embedded_mods:
            emb_tbl = tomlkit.inline_table()
            emb_tbl["mod_id"] = emb.mod_id
            if emb.version is not None:
                emb_tbl["version"] = emb.version
            if emb.filename is not None:
                emb_tbl["filename"] = emb.filename
            emb_arr.append(emb_tbl)
        tbl["embedded_mods"] = emb_arr

    if pkg.alternate_refs:
        alt_arr = tomlkit.array()
        for ref in pkg.alternate_refs:
            ref_tbl = tomlkit.inline_table()
            ref_tbl["source"] = ref.source.value
            ref_tbl["project_id"] = ref.project_id
            if ref.slug is not None:
                ref_tbl["slug"] = ref.slug
            if ref.version_id is not None:
                ref_tbl["version_id"] = ref.version_id
            alt_arr.append(ref_tbl)
        tbl["alternate_refs"] = alt_arr

    return tbl


__all__ = [
    "DEFAULT_LOCKFILE_NAME",
    "DEFAULT_MANIFEST_NAME",
    "InstallSide",
    "ReleaseChannel",
    "SourceType",
    "compute_manifest_hash",
    "load_lockfile",
    "load_manifest",
    "remove_mod_from_manifest",
    "save_lockfile",
    "save_manifest",
    "upsert_mod_in_manifest",
]
