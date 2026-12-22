"""Unit tests for ``modlist.toml`` and ``mods.lock`` persistence."""

from __future__ import annotations

from pathlib import Path

from mcpm.core.models import (
    DependencyKind,
    EnvironmentSupport,
    FileHashes,
    InstallSide,
    InstanceConfig,
    LockedDependency,
    LockedLoader,
    LockedPackage,
    Lockfile,
    ModEntry,
    ModLoader,
    ModManifest,
    SideRequirement,
    SourceType,
)
from mcpm.core.storage import (
    compute_manifest_hash,
    load_lockfile,
    load_manifest,
    remove_mod_from_manifest,
    save_lockfile,
    save_manifest,
    upsert_mod_in_manifest,
)

SHA512_A = "a" * 128


def test_manifest_round_trip_and_comment_preservation(tmp_path: Path) -> None:
    manifest_path = tmp_path / "modlist.toml"
    manifest = ModManifest(
        instance=InstanceConfig(
            name="survival-plus",
            minecraft_version="1.21.4",
            loader=ModLoader.FABRIC,
            side=InstallSide.CLIENT,
        ),
        mods={
            "sodium": ModEntry(
                source=SourceType.MODRINTH,
                id="AANobbMI",
                slug="sodium",
                version="^0.6.0",
            )
        },
    )
    save_manifest(manifest, manifest_path)

    # Inject a custom user comment that must survive upsert/remove operations.
    original_text = manifest_path.read_text(encoding="utf-8")
    manifest_path.write_text(
        "# My favorite shader-compatible pack\n" + original_text,
        encoding="utf-8",
    )

    hash_before = compute_manifest_hash(load_manifest(manifest_path))
    updated = upsert_mod_in_manifest(
        manifest_path,
        "lithium",
        ModEntry(source=SourceType.MODRINTH, id="gvQqBUqZ", slug="lithium", version="*"),
    )
    assert set(updated.mods.keys()) == {"sodium", "lithium"}
    assert "# My favorite shader-compatible pack" in manifest_path.read_text(encoding="utf-8")
    assert compute_manifest_hash(updated) != hash_before

    after_remove = remove_mod_from_manifest(manifest_path, "lithium")
    assert set(after_remove.mods.keys()) == {"sodium"}
    assert "# My favorite shader-compatible pack" in manifest_path.read_text(encoding="utf-8")
    assert compute_manifest_hash(after_remove) == hash_before


def test_lockfile_round_trip_is_deterministic(tmp_path: Path) -> None:
    lock_path = tmp_path / "mods.lock"
    pkg = LockedPackage(
        name="sodium",
        mod_ids=["sodium"],
        source=SourceType.MODRINTH,
        project_id="AANobbMI",
        version_id="ver-1",
        version="0.6.5",
        filename="sodium-0.6.5.jar",
        url="https://cdn.modrinth.com/sodium-0.6.5.jar",
        size=2048,
        hashes=FileHashes(sha512=SHA512_A),
        environment=EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.UNSUPPORTED,
        ),
        explicit=True,
        dependencies=[LockedDependency(name="fabric-api", kind=DependencyKind.REQUIRED)],
    )
    lock = Lockfile(
        manifest_hash="1" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.FABRIC,
        loader_version="0.16.10",
        loader_artifact=LockedLoader(
            loader=ModLoader.FABRIC,
            version="0.16.10",
            minecraft_version="1.21.4",
            side=InstallSide.CLIENT,
            artifact_kind="profile_json",
            filename="fabric-loader-0.16.10-1.21.4.json",
            url="https://meta.fabricmc.net/v2/versions/loader/1.21.4/0.16.10/profile/json",
            profile_id="fabric-loader-0.16.10-1.21.4",
        ),
        packages=[pkg],
    )
    save_lockfile(lock, lock_path)

    loaded = load_lockfile(lock_path)
    assert loaded.manifest_hash == lock.manifest_hash
    assert loaded.minecraft_version == "1.21.4"
    assert loaded.loader is ModLoader.FABRIC
    assert loaded.loader_version == "0.16.10"
    assert loaded.loader_artifact is not None
    assert loaded.loader_artifact.profile_id == "fabric-loader-0.16.10-1.21.4"
    assert len(loaded.packages) == 1
    assert loaded.packages[0].hashes.sha512 == SHA512_A
    assert loaded.packages[0].dependencies[0].name == "fabric-api"
