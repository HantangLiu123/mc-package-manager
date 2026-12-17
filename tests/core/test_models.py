"""Unit tests for ``mcpm.core.models``."""

from __future__ import annotations

import tomllib

import pytest
from pydantic import ValidationError

from mcpm.core.models import (
    DependencyKind,
    DependencySpec,
    EmbeddedMod,
    EnvironmentSupport,
    FileHashes,
    InstallSide,
    LockedDependency,
    LockedPackage,
    Lockfile,
    MetadataOrigin,
    ModLoader,
    ModManifest,
    PackageFile,
    PackageRelease,
    ProviderRef,
    SideRequirement,
    SourceType,
)

SHA512_A = "a" * 128
SHA512_B = "b" * 128
SHA1_A = "c" * 40


def test_file_hashes_normalize_match_and_merge() -> None:
    left = FileHashes(sha512=SHA512_A.upper())
    right = FileHashes(sha512=SHA512_A, sha1=SHA1_A, murmur2=123456789)
    conflict = FileHashes(sha512=SHA512_B)
    disjoint = FileHashes(sha1=SHA1_A)

    assert left.sha512 == SHA512_A
    assert left.matches(right) is True
    assert left.matches(conflict) is False
    assert left.matches(disjoint) is None

    merged = left.merge(right)
    assert merged.sha512 == SHA512_A
    assert merged.sha1 == SHA1_A
    assert merged.murmur2 == 123456789
    assert merged.best_hash() == ("sha512", SHA512_A)

    with pytest.raises(ValueError, match="conflicting"):
        left.merge(conflict)


def test_file_hashes_reject_invalid_length() -> None:
    with pytest.raises(ValidationError):
        FileHashes(sha512="deadbeef")


def test_provider_ref_parse() -> None:
    ref = ProviderRef.parse("modrinth:AANobbMI@mc1.21.4-0.6.5")
    assert ref.source is SourceType.MODRINTH
    assert ref.project_id == "AANobbMI"
    assert ref.version_id == "mc1.21.4-0.6.5"
    assert ref.canonical_key == "modrinth:AANobbMI"
    assert ref.release_key == "modrinth:AANobbMI@mc1.21.4-0.6.5"


def test_dependency_spec_requires_project_ref_or_mod_id() -> None:
    with pytest.raises(ValidationError):
        DependencySpec(version_range=">=1.0.0")

    jar_dep = DependencySpec(
        mod_id="fabric-api",
        version_range=">=0.110.0",
        kind=DependencyKind.REQUIRED,
        origin=MetadataOrigin.JAR_METADATA,
    )
    assert jar_dep.mod_id == "fabric-api"


def test_package_release_satisfied_mod_ids() -> None:
    release = PackageRelease(
        ref=ProviderRef(
            source=SourceType.MODRINTH,
            project_id="P7dR8mSH",
            slug="fabric-api",
            version_id="ver-1",
        ),
        version_number="0.110.0+1.21.4",
        game_versions=["1.21.4"],
        loaders=[ModLoader.FABRIC],
        files=[
            PackageFile(
                filename="fabric-api-0.110.0.jar",
                url="https://cdn.modrinth.com/data/P7dR8mSH/versions/ver-1/fabric-api.jar",
                size=1024,
                hashes=FileHashes(sha512=SHA512_A),
            )
        ],
        mod_ids=["fabric-api"],
        provides=["fabric"],
        embedded_mods=[EmbeddedMod(mod_id="fabric-api-base", version="0.4.50")],
    )

    assert release.supports(game_version="1.21.4", loader=ModLoader.FABRIC)
    assert not release.supports(game_version="1.21.4", loader=ModLoader.NEOFORGE)
    assert release.primary_file is not None
    assert release.satisfied_mod_ids() == {"fabric-api", "fabric", "fabric-api-base"}


def test_manifest_parses_toml_and_shorthand_entries() -> None:
    raw_toml = """
    schema_version = 1

    [instance]
    name = "fabric-smp"
    minecraft_version = "1.21.4"
    loader = "fabric"
    side = "client"

    [mods]
    sodium = "modrinth:sodium@^0.6.0"
    lithium = { source = "modrinth", slug = "lithium", version = "*" }
    server-only = { source = "modrinth", slug = "spark", side = "server" }
    disabled-mod = { source = "modrinth", slug = "iris", enabled = false }
    custom = "https://example.com/custom-mod.jar"
    """
    data = tomllib.loads(raw_toml)
    manifest = ModManifest.model_validate(data)

    assert manifest.mods["sodium"].source is SourceType.MODRINTH
    assert manifest.mods["sodium"].slug == "sodium"
    assert manifest.mods["sodium"].version == "^0.6.0"
    assert manifest.mods["custom"].source is SourceType.DIRECT
    assert str(manifest.mods["custom"].url) == "https://example.com/custom-mod.jar"

    active = manifest.active_mods()
    assert set(active.keys()) == {"sodium", "lithium", "custom"}


def test_lockfile_canonicalization_and_side_filter() -> None:
    pkg_z = LockedPackage(
        name="sodium",
        mod_ids=["sodium"],
        source=SourceType.MODRINTH,
        project_id="AANobbMI",
        version_id="v1",
        version="0.6.5",
        filename="sodium.jar",
        url="https://cdn.modrinth.com/sodium.jar",
        size=500,
        hashes=FileHashes(sha512=SHA512_A),
        environment=EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.UNSUPPORTED,
        ),
        explicit=True,
        dependencies=[
            LockedDependency(name="fabric-api", kind=DependencyKind.REQUIRED),
        ],
    )
    pkg_a = LockedPackage(
        name="fabric-api",
        mod_ids=["fabric-api"],
        source=SourceType.MODRINTH,
        project_id="P7dR8mSH",
        version_id="v2",
        version="0.110.0",
        filename="fabric-api.jar",
        url="https://cdn.modrinth.com/fabric-api.jar",
        size=900,
        hashes=FileHashes(sha512=SHA512_B),
        environment=EnvironmentSupport(
            client=SideRequirement.REQUIRED,
            server=SideRequirement.REQUIRED,
        ),
        explicit=False,
    )

    lock = Lockfile(
        manifest_hash="0" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.FABRIC,
        packages=[pkg_z, pkg_a],
    )

    canonical = lock.canonicalized()
    assert [p.name for p in canonical.packages] == ["fabric-api", "sodium"]
    assert [p.name for p in canonical.packages_for_side(InstallSide.SERVER)] == ["fabric-api"]
    assert [p.name for p in canonical.packages_for_side(InstallSide.CLIENT)] == [
        "fabric-api",
        "sodium",
    ]
