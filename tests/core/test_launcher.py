"""Tests for ``AuthManager``, ``AuthStore``, and ``GameLauncher``."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from minecraft_launcher_lib.types import MinecraftOptions

from mcpm.core.events import EventKind, ProgressEvent
from mcpm.core.exceptions import AuthError, LaunchError
from mcpm.core.launcher import (
    AccountProfile,
    AuthManager,
    AuthStore,
    GameLauncher,
    KeyringSecretBackend,
    LaunchConfig,
    LaunchPlan,
    SecretBackendUnavailableError,
    offline_uuid,
    redact_launch_command,
)
from mcpm.core.models import InstallSide, LockedLoader, Lockfile, ModLoader


class _StubAuthBackend:
    def __init__(self) -> None:
        self.refresh_calls = 0

    def get_secure_login_data(self, client_id: str, redirect_uri: str) -> tuple[str, str, str]:
        return (
            f"https://login.live.com/oauth20?client_id={client_id}&redirect_uri={redirect_uri}",
            "state-xyz",
            "verifier-abc",
        )

    def parse_auth_code_url(self, url: str, state: str | None) -> str:
        assert state == "state-xyz"
        return "parsed-auth-code"

    def complete_login(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        auth_code: str,
        code_verifier: str,
    ) -> dict[str, str]:
        assert auth_code == "parsed-auth-code"
        assert code_verifier == "verifier-abc"
        return {
            "id": "12345678-1234-5678-1234-567812345678",
            "name": "Alex",
            "access_token": "tok-initial",
            "refresh_token": "ref-initial",
        }

    def complete_refresh(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str | None,
        refresh_token: str,
    ) -> dict[str, str]:
        self.refresh_calls += 1
        assert refresh_token == "ref-initial"
        return {
            "id": "12345678-1234-5678-1234-567812345678",
            "name": "Alex",
            "access_token": "tok-refreshed",
            "refresh_token": "ref-next",
        }


class _MemorySecretBackend:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_secret(self, service: str, key: str) -> str | None:
        return self.data.get((service, key))

    def set_secret(self, service: str, key: str, value: str) -> None:
        self.data[(service, key)] = value

    def delete_secret(self, service: str, key: str) -> None:
        self.data.pop((service, key), None)


class _UnavailableSecretBackend:
    def get_secret(self, service: str, key: str) -> str | None:
        raise SecretBackendUnavailableError("No keyring available")

    def set_secret(self, service: str, key: str, value: str) -> None:
        raise SecretBackendUnavailableError("No keyring available")

    def delete_secret(self, service: str, key: str) -> None:
        return None


@pytest.mark.asyncio
async def test_auth_manager_offline_microsoft_login_and_auto_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = _MemorySecretBackend()
    store = AuthStore(tmp_path / "auth.json", secret_backend=secrets)
    backend = _StubAuthBackend()
    manager = AuthManager(store=store, backend=backend)

    assert manager.get_active_account() is None
    with pytest.raises(AuthError, match="No signed-in"):
        await manager.ensure_valid_account()

    # Offline profile has deterministic Minecraft UUIDv3
    offline_acc = manager.save_offline_account("Steve")
    assert offline_acc.account_type == "offline"
    assert offline_acc.uuid == offline_uuid("Steve")
    assert manager.get_active_account() is not None

    # Microsoft PKCE login flow stores tokens in SecretBackend, NOT in auth.json
    session = manager.start_microsoft_login(client_id="azure-app-id")
    assert "azure-app-id" in session.login_url
    ms_acc = await manager.complete_microsoft_login(
        session, "http://localhost:8080/callback?code=raw&state=state-xyz"
    )
    assert ms_acc.username == "Alex"
    assert ms_acc.access_token == "tok-initial"
    assert ms_acc.token_storage == "keyring"

    raw_json_on_disk = store.path.read_text(encoding="utf-8")
    assert "tok-initial" not in raw_json_on_disk
    assert "ref-initial" not in raw_json_on_disk
    assert len(secrets.data) == 2

    reloaded = manager.get_active_account()
    assert reloaded is not None
    assert reloaded.access_token == "tok-initial"
    assert reloaded.refresh_token == "ref-initial"

    # Force expiry and verify auto-refresh updates stored token in keyring
    expired = ms_acc.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(minutes=5)})
    store.save(expired)
    monkeypatch.setenv("MCPM_MS_CLIENT_ID", "azure-app-id")

    refreshed = await manager.ensure_valid_account()
    assert backend.refresh_calls == 1
    assert refreshed.access_token == "tok-refreshed"
    assert refreshed.refresh_token == "ref-next"
    assert "tok-refreshed" not in store.path.read_text(encoding="utf-8")

    # One-shot offline override does not overwrite saved Microsoft profile
    temp_offline = await manager.ensure_valid_account(offline_username="DevUser")
    assert temp_offline.username == "DevUser"
    saved = manager.get_active_account()
    assert saved is not None and saved.username == "Alex"

    assert manager.logout() is True
    assert manager.get_active_account() is None
    assert secrets.data == {}


def test_keyring_chunking_and_headless_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backing: dict[tuple[str, str], str] = {}

    monkeypatch.setattr("keyring.get_password", lambda s, k: backing.get((s, k)))
    monkeypatch.setattr("keyring.set_password", lambda s, k, v: backing.__setitem__((s, k), v))
    monkeypatch.setattr("keyring.delete_password", lambda s, k: backing.pop((s, k), None))

    kb = KeyringSecretBackend(chunk_size=100)
    long_token = "A" * 255
    kb.set_secret("mcpm", "tok", long_token)
    assert len(backing) == 4  # header + 3 chunks
    assert kb.get_secret("mcpm", "tok") == long_token
    kb.delete_secret("mcpm", "tok")
    assert backing == {}

    # Unavailable keyring rejects plaintext by default
    profile = AccountProfile(
        username="Alex",
        uuid="1234",
        account_type="microsoft",
        access_token="secret-jwt",
        refresh_token="secret-ref",
    )
    strict_store = AuthStore(
        tmp_path / "strict.json",
        secret_backend=_UnavailableSecretBackend(),
        allow_plaintext_fallback=False,
    )
    with pytest.raises(AuthError, match="MCPM_ALLOW_PLAINTEXT_AUTH=1"):
        strict_store.save(profile)

    # Explicit opt-in allows file storage fallback
    fallback_store = AuthStore(
        tmp_path / "fallback.json",
        secret_backend=_UnavailableSecretBackend(),
        allow_plaintext_fallback=True,
    )
    saved = fallback_store.save(profile)
    assert saved.token_storage == "file"
    loaded = fallback_store.load()
    assert loaded is not None and loaded.access_token == "secret-jwt"


def test_redact_launch_command() -> None:
    cmd = [
        "java",
        "-Xmx4G",
        "--username",
        "Alex",
        "--accessToken",
        "super-secret-jwt",
        "--accessToken=inline-secret",
    ]
    assert redact_launch_command(cmd) == [
        "java",
        "-Xmx4G",
        "--username",
        "Alex",
        "--accessToken",
        "<REDACTED>",
        "--accessToken=<REDACTED>",
    ]


class _StubCommandBackend:
    def __init__(self) -> None:
        self.last_options: MinecraftOptions | None = None

    def build_client_command(
        self,
        *,
        profile_id: str,
        runtime_dir: Path,
        options: MinecraftOptions,
    ) -> list[str]:
        self.last_options = options
        return [
            str(options.get("executablePath", "java")),
            *options.get("jvmArguments", []),
            "-Dprofile=" + profile_id,
            "--gameDir",
            str(options.get("gameDirectory", "")),
        ]


class _ListSink:
    def __init__(self) -> None:
        self.events: list[ProgressEvent] = []

    async def emit(self, event: ProgressEvent) -> None:
        self.events.append(event)


def test_game_launcher_prepare_client_and_server_plans(tmp_path: Path) -> None:
    fake_java = tmp_path / ("java.exe" if sys.platform == "win32" else "java")
    fake_java.write_text("stub", encoding="utf-8")

    runtime_dir = tmp_path / "runtime"
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()

    profile_id = "fabric-loader-0.16.10-1.21.4"
    lock_client = Lockfile(
        manifest_hash="0" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.FABRIC,
        loader_version="0.16.10",
        loader_artifact=LockedLoader(
            loader=ModLoader.FABRIC,
            version="0.16.10",
            minecraft_version="1.21.4",
            side=InstallSide.CLIENT,
            artifact_kind="profile_json",
            filename=f"{profile_id}.json",
            url="https://meta.fabricmc.net/v2/versions/loader/1.21.4/0.16.10/profile/json",
            profile_id=profile_id,
        ),
        side=InstallSide.CLIENT,
    )

    cmd_backend = _StubCommandBackend()
    launcher = GameLauncher(command_backend=cmd_backend)
    account = AuthManager.create_offline_account("Steve")
    cfg = LaunchConfig(
        instance_dir=instance_dir,
        runtime_dir=runtime_dir,
        java_path=fake_java,
        min_ram_mb=512,
        max_ram_mb=4096,
        extra_jvm_args=["-XX:+UseG1GC"],
        server_address="play.example.com:25565",
    )

    # Fails cleanly when client profile is not yet installed
    with pytest.raises(LaunchError, match="not installed"):
        launcher.prepare_client_launch(lock_client, cfg, account)

    # Create installed profile json and prepare plan
    ver_dir = runtime_dir / "versions" / profile_id
    ver_dir.mkdir(parents=True)
    (ver_dir / f"{profile_id}.json").write_text("{}", encoding="utf-8")

    plan = launcher.prepare_client_launch(lock_client, cfg, account)
    assert plan.profile_id == profile_id
    assert plan.working_dir == instance_dir.resolve()
    assert "-Xms512M" in plan.command
    assert "-Xmx4096M" in plan.command
    assert "-XX:+UseG1GC" in plan.command
    assert cmd_backend.last_options is not None
    assert cmd_backend.last_options.get("gameDirectory") == str(instance_dir.resolve())
    assert cmd_backend.last_options.get("quickPlayMultiplayer") == "play.example.com:25565"

    # Server plan: Fabric server jar
    fabric_srv_dir = tmp_path / "fabric-server"
    fabric_srv_dir.mkdir()
    fab_jar = fabric_srv_dir / "fabric-server-mc.1.21.4-loader.0.16.10-launcher.1.0.1.jar"
    fab_jar.write_bytes(b"jar")
    lock_fab_srv = Lockfile(
        manifest_hash="0" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.FABRIC,
        loader_version="0.16.10",
        side=InstallSide.SERVER,
    )
    srv_plan = launcher.prepare_server_launch(
        lock_fab_srv,
        LaunchConfig(
            instance_dir=fabric_srv_dir,
            side=InstallSide.SERVER,
            java_path=fake_java,
            max_ram_mb=2048,
        ),
    )
    assert srv_plan.command == [str(fake_java), "-Xmx2048M", "-jar", str(fab_jar), "nogui"]

    # Server plan: NeoForge @libraries/.../(win|unix)_args.txt
    nf_srv_dir = tmp_path / "nf-server"
    args_name = "win_args.txt" if sys.platform == "win32" else "unix_args.txt"
    nf_args = nf_srv_dir / "libraries" / "net" / "neoforged" / "neoforge" / "21.4.115" / args_name
    nf_args.parent.mkdir(parents=True)
    nf_args.write_text("-cp ...", encoding="utf-8")
    lock_nf_srv = Lockfile(
        manifest_hash="0" * 64,
        minecraft_version="1.21.4",
        loader=ModLoader.NEOFORGE,
        loader_version="21.4.115",
        side=InstallSide.SERVER,
    )
    nf_plan = launcher.prepare_server_launch(
        lock_nf_srv,
        LaunchConfig(instance_dir=nf_srv_dir, side=InstallSide.SERVER, java_path=fake_java),
    )
    assert nf_plan.command[0] == str(fake_java)
    assert nf_plan.command[1] == f"@libraries/net/neoforged/neoforge/21.4.115/{args_name}"
    assert nf_plan.command[-1] == "nogui"


@pytest.mark.asyncio
async def test_game_launcher_spawns_and_streams_output(tmp_path: Path) -> None:
    sink = _ListSink()
    launcher = GameLauncher(event_sink=sink)
    plan = LaunchPlan(
        command=[sys.executable, "-c", "print('[12:00:00] [main/INFO]: Ready!')"],
        working_dir=tmp_path,
        side=InstallSide.CLIENT,
        java_path=Path(sys.executable),
    )
    result = await launcher.launch(plan)
    assert result.exit_code == 0
    kinds = [ev.kind for ev in sink.events]
    assert EventKind.LAUNCH_STARTED in kinds
    assert EventKind.LAUNCH_OUTPUT in kinds
    assert EventKind.LAUNCH_EXITED in kinds
    output_lines = [ev.message for ev in sink.events if ev.kind is EventKind.LAUNCH_OUTPUT]
    assert any("Ready!" in line for line in output_lines)
