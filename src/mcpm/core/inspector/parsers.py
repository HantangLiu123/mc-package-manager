"""Parsers for Fabric, Quilt, Forge, NeoForge, and Jar-in-Jar metadata inside ``.jar`` archives."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from mcpm.core.exceptions import InspectionError
from mcpm.core.inspector.remote_zip import LocalZipReader, ZipArchiveReader
from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    MetadataOrigin,
    ModLoader,
    SideRequirement,
)
from mcpm.core.models.package import DependencySpec, EmbeddedMod

_VIRTUAL_LOADER_IDS = frozenset({"fabricloader", "quilt_loader", "forge", "neoforge", "fml"})
_IGNORED_RUNTIME_IDS = frozenset({"minecraft", "java", "mixinextras", "sponge-mixin"})
_EMBEDDED_FILENAME_VERSION_RE = re.compile(
    r"^(.+?)[-_]v?(\d+(?:\.\d+)+(?:[-+._][0-9a-zA-Z.-]+)?)\.jar$",
    re.IGNORECASE,
)


class JarMetadata(BaseModel):
    """Structured metadata extracted directly from a Minecraft mod ``.jar`` archive."""

    loader: ModLoader | None = None
    mod_ids: list[str] = Field(default_factory=list)
    provides: list[str] = Field(default_factory=list)
    version: str | None = None
    name: str | None = None
    environment: EnvironmentSupport = Field(default_factory=EnvironmentSupport)
    minecraft_constraint: str | None = None
    loader_constraint: str | None = None
    dependencies: list[DependencySpec] = Field(default_factory=list)
    embedded_mods: list[EmbeddedMod] = Field(default_factory=list)
    raw_manifest_files: list[str] = Field(default_factory=list)

    def satisfied_mod_ids(self) -> set[str]:
        """All runtime mod IDs satisfied by this archive (self + provides + embedded jars)."""
        ids = set(self.mod_ids) | set(self.provides)
        ids.update(emb.mod_id for emb in self.embedded_mods)
        return ids


async def parse_jar_archive(
    reader: ZipArchiveReader,
    *,
    inspect_nested_jars: bool = True,
    max_nested_jar_bytes: int = 2 * 1024 * 1024,
) -> JarMetadata:
    """Inspect a ZIP/JAR archive via ``reader`` and parse all recognized mod manifests."""
    entries = await reader.list_entries()
    entry_set = set(entries)

    metadata = JarMetadata()
    declared_jar_paths: list[str] = []
    manifest_mf_version: str | None = None

    if "META-INF/MANIFEST.MF" in entry_set:
        manifest_mf_version = _parse_manifest_mf_version(
            await reader.read_entry("META-INF/MANIFEST.MF")
        )

    # 1. Fabric (`fabric.mod.json`)
    if "fabric.mod.json" in entry_set:
        raw = await reader.read_entry("fabric.mod.json")
        fabric_meta, fabric_jars = _parse_fabric_mod_json(raw)
        metadata = _merge_metadata(metadata, fabric_meta)
        metadata.raw_manifest_files.append("fabric.mod.json")
        declared_jar_paths.extend(fabric_jars)

    # 2. Quilt (`quilt.mod.json`)
    if "quilt.mod.json" in entry_set:
        raw = await reader.read_entry("quilt.mod.json")
        quilt_meta, quilt_jars = _parse_quilt_mod_json(raw)
        metadata = _merge_metadata(metadata, quilt_meta)
        metadata.raw_manifest_files.append("quilt.mod.json")
        declared_jar_paths.extend(quilt_jars)

    # 3. NeoForge (`META-INF/neoforge.mods.toml`)
    if "META-INF/neoforge.mods.toml" in entry_set:
        raw = await reader.read_entry("META-INF/neoforge.mods.toml")
        nf_meta = _parse_mods_toml(
            raw,
            default_loader=ModLoader.NEOFORGE,
            jar_version=manifest_mf_version,
        )
        metadata = _merge_metadata(metadata, nf_meta)
        metadata.raw_manifest_files.append("META-INF/neoforge.mods.toml")

    # 4. Forge / legacy NeoForge (`META-INF/mods.toml`)
    if "META-INF/mods.toml" in entry_set:
        raw = await reader.read_entry("META-INF/mods.toml")
        forge_meta = _parse_mods_toml(
            raw,
            default_loader=ModLoader.FORGE,
            jar_version=manifest_mf_version,
        )
        metadata = _merge_metadata(metadata, forge_meta)
        metadata.raw_manifest_files.append("META-INF/mods.toml")

    # 5. Forge/NeoForge Jar-in-Jar metadata (`META-INF/jarjar/metadata.json`)
    jarjar_by_path: dict[str, EmbeddedMod] = {}
    if "META-INF/jarjar/metadata.json" in entry_set:
        raw = await reader.read_entry("META-INF/jarjar/metadata.json")
        jarjar_by_path = _parse_jarjar_metadata(raw)
        metadata.raw_manifest_files.append("META-INF/jarjar/metadata.json")
        declared_jar_paths.extend(jarjar_by_path.keys())

    # 6. Collect all nested jars (declared + any `META-INF/jars/*.jar` entries).
    discovered_jar_paths = [
        path
        for path in entries
        if path.startswith("META-INF/jars/") and path.lower().endswith(".jar")
    ]
    all_nested_paths = list(dict.fromkeys([*declared_jar_paths, *discovered_jar_paths]))

    embedded_by_id: dict[str, EmbeddedMod] = {}
    for nested_path in all_nested_paths:
        normalized_path = nested_path.lstrip("/")
        nested_embedded = await _inspect_embedded_jar(
            reader=reader,
            entry_set=entry_set,
            nested_path=normalized_path,
            jarjar_hint=jarjar_by_path.get(normalized_path),
            inspect_nested=inspect_nested_jars,
            max_bytes=max_nested_jar_bytes,
        )
        for emb in nested_embedded:
            embedded_by_id.setdefault(emb.mod_id, emb)

    if embedded_by_id:
        metadata.embedded_mods = sorted(embedded_by_id.values(), key=lambda e: e.mod_id)

    return metadata


async def _inspect_embedded_jar(
    *,
    reader: ZipArchiveReader,
    entry_set: set[str],
    nested_path: str,
    jarjar_hint: EmbeddedMod | None,
    inspect_nested: bool,
    max_bytes: int,
) -> list[EmbeddedMod]:
    filename = PurePosixPath(nested_path).name

    if inspect_nested and nested_path in entry_set:
        size = await reader.entry_size(nested_path)
        if size is not None and size <= max_bytes:
            try:
                nested_bytes = await reader.read_entry(nested_path)
                nested_meta = await parse_jar_archive(
                    LocalZipReader(nested_bytes),
                    inspect_nested_jars=False,
                )
                results: list[EmbeddedMod] = []
                for mod_id in (*nested_meta.mod_ids, *nested_meta.provides):
                    results.append(
                        EmbeddedMod(
                            mod_id=mod_id,
                            version=nested_meta.version,
                            filename=filename,
                        )
                    )
                if results:
                    return results
            except InspectionError:
                pass

    if jarjar_hint is not None:
        return [jarjar_hint]

    inferred_id, inferred_version = _infer_embedded_from_filename(filename)
    return [EmbeddedMod(mod_id=inferred_id, version=inferred_version, filename=filename)]


def _infer_embedded_from_filename(filename: str) -> tuple[str, str | None]:
    match = _EMBEDDED_FILENAME_VERSION_RE.match(filename)
    if match:
        return match.group(1).lower(), match.group(2)
    stem = filename[:-4] if filename.lower().endswith(".jar") else filename
    return stem.lower() or "embedded", None


def _parse_manifest_mf_version(raw: bytes) -> str | None:
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.lower().startswith("implementation-version:"):
            val = line.split(":", 1)[1].strip()
            if val:
                return val
    return None


def _parse_environment_string(raw: str | None) -> EnvironmentSupport:
    if not raw:
        return EnvironmentSupport()
    val = raw.strip().lower()
    if val == "*":
        return EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.REQUIRED,
        )
    if val == "client":
        return EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.UNSUPPORTED,
        )
    if val == "server":
        return EnvironmentSupport(
            client=SideRequirement.UNSUPPORTED,
            server=SideRequirement.REQUIRED,
        )
    return EnvironmentSupport()


def _normalize_fabric_range(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, list):
        parts = [str(item).strip() for item in raw if str(item).strip()]
        return " || ".join(parts) if parts else None
    return str(raw)


def _parse_fabric_mod_json(raw: bytes) -> tuple[JarMetadata, list[str]]:
    try:
        data = json.loads(raw.decode("utf-8-sig"), strict=False)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InspectionError(f"Invalid fabric.mod.json: {exc}") from exc

    if not isinstance(data, dict):
        raise InspectionError("fabric.mod.json root must be a JSON object")

    mod_id = str(data.get("id") or "").strip()
    mod_ids = [mod_id] if mod_id else []
    provides = [
        str(p).strip()
        for p in data.get("provides") or []
        if isinstance(p, str) and p.strip()
    ]

    mc_constraint: str | None = None
    loader_constraint: str | None = None
    dependencies: list[DependencySpec] = []

    def _collect_map(raw_map: Any, kind: DependencyKind) -> None:
        nonlocal mc_constraint, loader_constraint
        if not isinstance(raw_map, dict):
            return
        for dep_id_raw, version_raw in raw_map.items():
            dep_id = str(dep_id_raw).strip()
            if not dep_id:
                continue
            version_range = _normalize_fabric_range(version_raw)
            lower = dep_id.lower()
            if lower == "minecraft":
                if kind is DependencyKind.REQUIRED and version_range:
                    mc_constraint = version_range
                continue
            if lower in _VIRTUAL_LOADER_IDS:
                if kind is DependencyKind.REQUIRED and version_range:
                    loader_constraint = version_range
                continue
            if lower in _IGNORED_RUNTIME_IDS:
                continue
            dependencies.append(
                DependencySpec(
                    mod_id=dep_id,
                    version_range=version_range,
                    kind=kind,
                    origin=MetadataOrigin.JAR_METADATA,
                )
            )

    _collect_map(data.get("depends"), DependencyKind.REQUIRED)
    _collect_map(data.get("recommends"), DependencyKind.OPTIONAL)
    _collect_map(data.get("suggests"), DependencyKind.OPTIONAL)
    _collect_map(data.get("breaks"), DependencyKind.INCOMPATIBLE)
    _collect_map(data.get("conflicts"), DependencyKind.INCOMPATIBLE)

    jars: list[str] = []
    for jar_entry in data.get("jars") or []:
        if isinstance(jar_entry, dict) and jar_entry.get("file"):
            jars.append(str(jar_entry["file"]))

    meta = JarMetadata(
        loader=ModLoader.FABRIC,
        mod_ids=mod_ids,
        provides=provides,
        version=str(data["version"]) if data.get("version") is not None else None,
        name=str(data["name"]) if data.get("name") is not None else None,
        environment=_parse_environment_string(data.get("environment")),
        minecraft_constraint=mc_constraint,
        loader_constraint=loader_constraint,
        dependencies=dependencies,
    )
    return meta, jars


def _parse_quilt_mod_json(raw: bytes) -> tuple[JarMetadata, list[str]]:
    try:
        data = json.loads(raw.decode("utf-8-sig"), strict=False)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InspectionError(f"Invalid quilt.mod.json: {exc}") from exc

    if not isinstance(data, dict):
        raise InspectionError("quilt.mod.json root must be a JSON object")

    ql = data.get("quilt_loader")
    if not isinstance(ql, dict):
        raise InspectionError("quilt.mod.json missing 'quilt_loader' section")

    mod_id = str(ql.get("id") or "").strip()
    mod_ids = [mod_id] if mod_id else []

    provides: list[str] = []
    for item in ql.get("provides") or []:
        if isinstance(item, str) and item.strip():
            provides.append(item.strip())
        elif isinstance(item, dict) and item.get("id"):
            provides.append(str(item["id"]).strip())

    mc_constraint: str | None = None
    loader_constraint: str | None = None
    dependencies: list[DependencySpec] = []

    def _collect_list(raw_list: Any, default_kind: DependencyKind) -> None:
        nonlocal mc_constraint, loader_constraint
        if not isinstance(raw_list, list):
            return
        for item in raw_list:
            if isinstance(item, str):
                dep_id = item.strip()
                version_range = None
                kind = default_kind
            elif isinstance(item, dict) and item.get("id"):
                dep_id = str(item["id"]).strip()
                version_range = _normalize_fabric_range(item.get("versions"))
                kind = (
                    DependencyKind.OPTIONAL
                    if item.get("optional") and default_kind is DependencyKind.REQUIRED
                    else default_kind
                )
            else:
                continue

            lower = dep_id.lower()
            if lower == "minecraft":
                if kind is DependencyKind.REQUIRED and version_range:
                    mc_constraint = version_range
                continue
            if lower in _VIRTUAL_LOADER_IDS:
                if kind is DependencyKind.REQUIRED and version_range:
                    loader_constraint = version_range
                continue
            if lower in _IGNORED_RUNTIME_IDS:
                continue
            dependencies.append(
                DependencySpec(
                    mod_id=dep_id,
                    version_range=version_range,
                    kind=kind,
                    origin=MetadataOrigin.JAR_METADATA,
                )
            )

    _collect_list(ql.get("depends"), DependencyKind.REQUIRED)
    _collect_list(ql.get("breaks"), DependencyKind.INCOMPATIBLE)

    jars = [str(j) for j in ql.get("jars") or [] if isinstance(j, str) and j.strip()]
    ql_meta = ql.get("metadata") or {}
    mc_section = data.get("minecraft") or {}
    env_raw = mc_section.get("environment") if isinstance(mc_section, dict) else None

    meta = JarMetadata(
        loader=ModLoader.QUILT,
        mod_ids=mod_ids,
        provides=provides,
        version=str(ql["version"]) if ql.get("version") is not None else None,
        name=str(ql_meta["name"]) if isinstance(ql_meta, dict) and ql_meta.get("name") else None,
        environment=_parse_environment_string(env_raw),
        minecraft_constraint=mc_constraint,
        loader_constraint=loader_constraint,
        dependencies=dependencies,
    )
    return meta, jars


def _parse_mods_toml(
    raw: bytes,
    *,
    default_loader: ModLoader,
    jar_version: str | None = None,
) -> JarMetadata:
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InspectionError(f"Invalid mods.toml: {exc}") from exc

    mods_list = data.get("mods") or []
    mod_ids: list[str] = []
    version: str | None = None
    name: str | None = None

    for idx, mod_entry in enumerate(mods_list):
        if not isinstance(mod_entry, dict):
            continue
        mod_id = str(mod_entry.get("modId") or "").strip()
        if mod_id:
            mod_ids.append(mod_id)
        if idx == 0:
            raw_ver = mod_entry.get("version")
            if raw_ver is not None:
                ver_str = str(raw_ver).strip()
                if ver_str == "${file.jarVersion}" and jar_version:
                    version = jar_version
                elif not ver_str.startswith("${"):
                    version = ver_str
            if mod_entry.get("displayName"):
                name = str(mod_entry["displayName"])

    loader = default_loader
    mc_constraint: str | None = None
    loader_constraint: str | None = None
    dependencies: list[DependencySpec] = []

    raw_deps = data.get("dependencies") or {}
    dep_entries: list[dict[str, Any]] = []
    if isinstance(raw_deps, dict):
        for value in raw_deps.values():
            if isinstance(value, list):
                dep_entries.extend(item for item in value if isinstance(item, dict))
    elif isinstance(raw_deps, list):
        dep_entries.extend(item for item in raw_deps if isinstance(item, dict))

    for dep in dep_entries:
        dep_id = str(dep.get("modId") or "").strip()
        if not dep_id:
            continue
        version_range = str(dep["versionRange"]).strip() if dep.get("versionRange") else None
        kind = _parse_forge_dep_kind(dep)
        lower = dep_id.lower()

        if lower == "minecraft":
            if kind is DependencyKind.REQUIRED and version_range:
                mc_constraint = version_range
            continue
        if lower in _VIRTUAL_LOADER_IDS:
            if lower == "neoforge":
                loader = ModLoader.NEOFORGE
            if kind is DependencyKind.REQUIRED and version_range:
                loader_constraint = version_range
            continue
        if lower in _IGNORED_RUNTIME_IDS:
            continue

        dependencies.append(
            DependencySpec(
                mod_id=dep_id,
                version_range=version_range,
                kind=kind,
                origin=MetadataOrigin.JAR_METADATA,
            )
        )

    environment = EnvironmentSupport()
    if data.get("clientSideOnly") is True:
        environment = EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.UNSUPPORTED,
        )

    return JarMetadata(
        loader=loader,
        mod_ids=mod_ids,
        version=version,
        name=name,
        environment=environment,
        minecraft_constraint=mc_constraint,
        loader_constraint=loader_constraint,
        dependencies=dependencies,
    )


def _parse_forge_dep_kind(dep: dict[str, Any]) -> DependencyKind:
    raw_type = dep.get("type")
    if isinstance(raw_type, str):
        lowered = raw_type.strip().lower()
        if lowered == "required":
            return DependencyKind.REQUIRED
        if lowered == "incompatible":
            return DependencyKind.INCOMPATIBLE
        return DependencyKind.OPTIONAL
    mandatory = dep.get("mandatory")
    if mandatory is False:
        return DependencyKind.OPTIONAL
    return DependencyKind.REQUIRED


def _parse_jarjar_metadata(raw: bytes) -> dict[str, EmbeddedMod]:
    try:
        data = json.loads(raw.decode("utf-8-sig"), strict=False)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}

    result: dict[str, EmbeddedMod] = {}
    for item in data.get("jars") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").lstrip("/")
        ident = item.get("identifier") or {}
        ver = item.get("version") or {}
        artifact = str(ident.get("artifact") or "").strip() if isinstance(ident, dict) else ""
        art_ver = (
            str(ver.get("artifactVersion") or "").strip() if isinstance(ver, dict) else None
        )
        if not path:
            continue
        filename = PurePosixPath(path).name
        if not artifact:
            artifact, fallback_ver = _infer_embedded_from_filename(filename)
            art_ver = art_ver or fallback_ver
        result[path] = EmbeddedMod(
            mod_id=artifact.lower(),
            version=art_ver or None,
            filename=filename,
        )
    return result


def _merge_metadata(base: JarMetadata, incoming: JarMetadata) -> JarMetadata:
    mod_ids = list(dict.fromkeys([*base.mod_ids, *incoming.mod_ids]))
    provides = list(dict.fromkeys([*base.provides, *incoming.provides]))

    seen_deps = {
        (d.mod_id, d.kind, d.version_range)
        for d in base.dependencies
    }
    deps = list(base.dependencies)
    for dep in incoming.dependencies:
        key = (dep.mod_id, dep.kind, dep.version_range)
        if key not in seen_deps:
            seen_deps.add(key)
            deps.append(dep)

    env = EnvironmentSupport(
        client=(
            base.environment.client
            if base.environment.client is not SideRequirement.UNKNOWN
            else incoming.environment.client
        ),
        server=(
            base.environment.server
            if base.environment.server is not SideRequirement.UNKNOWN
            else incoming.environment.server
        ),
    )

    return JarMetadata(
        loader=base.loader or incoming.loader,
        mod_ids=mod_ids,
        provides=provides,
        version=base.version or incoming.version,
        name=base.name or incoming.name,
        environment=env,
        minecraft_constraint=base.minecraft_constraint or incoming.minecraft_constraint,
        loader_constraint=base.loader_constraint or incoming.loader_constraint,
        dependencies=deps,
        embedded_mods=list(base.embedded_mods) or list(incoming.embedded_mods),
        raw_manifest_files=list(base.raw_manifest_files),
    )
