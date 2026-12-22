"""Microsoft OAuth (PKCE), OS keyring token storage, and offline account management."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

import keyring
import keyring.errors
import minecraft_launcher_lib as mll
from pydantic import BaseModel, Field

from mcpm.core.exceptions import AuthError

DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
KEYRING_SERVICE_NAME = "mcpm"
_DEFAULT_TOKEN_TTL_HOURS = 20
# Windows Credential Manager enforces a 2560-byte (1280 UTF-16 char) per-entry limit.
_KEYRING_CHUNK_SIZE = 900
_CHUNK_HEADER_PREFIX = "__mcpm_chunks__:"

TokenStorageMode = Literal["keyring", "file", "none"]


def default_auth_path() -> Path:
    """Return the platform-appropriate default path for non-sensitive account metadata."""
    env_override = os.environ.get("MCPM_AUTH_FILE")
    if env_override:
        return Path(env_override).expanduser()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "mcpm" / "auth.json"

    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "mcpm" / "auth.json"

    return Path.home() / ".local" / "share" / "mcpm" / "auth.json"


def offline_uuid(username: str) -> str:
    """Compute Minecraft's standard deterministic offline-mode player UUID (UUIDv3)."""
    return str(uuid.uuid3(uuid.NAMESPACE_DNS, f"OfflinePlayer:{username}"))


class AccountProfile(BaseModel):
    """Authenticated Minecraft player profile (Microsoft OAuth or offline dev mode)."""

    username: str = Field(min_length=1)
    uuid: str = Field(min_length=1)
    account_type: Literal["microsoft", "offline"] = "microsoft"
    access_token: str = ""
    refresh_token: str | None = None
    token_storage: TokenStorageMode = "none"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime | None = None

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True if a Microsoft access token is past its estimated expiry."""
        if self.account_type == "offline" or self.expires_at is None:
            return False
        current = now or datetime.now(UTC)
        return current >= self.expires_at


class SecretBackendUnavailableError(AuthError):
    """Raised when no OS keyring/credential backend is available."""


class SecretBackend(Protocol):
    """Pluggable OS-encrypted secret store (Windows Credential Manager, Keychain, SecretService)."""

    def get_secret(self, service: str, key: str) -> str | None:
        """Retrieve a secret string or ``None`` if absent."""
        ...

    def set_secret(self, service: str, key: str, value: str) -> None:
        """Persist a secret string securely."""
        ...

    def delete_secret(self, service: str, key: str) -> None:
        """Delete a stored secret if present."""
        ...


class KeyringSecretBackend:
    """Cross-platform ``SecretBackend`` backed by ``keyring`` with chunking for long tokens.

    Windows Credential Manager limits each credential blob to 2,560 bytes (~1,280
    UTF-16 characters). Long OAuth tokens are transparently split into fixed-size
    chunks so storage never fails on Windows.
    """

    def __init__(self, *, chunk_size: int = _KEYRING_CHUNK_SIZE) -> None:
        self._chunk_size = max(64, chunk_size)

    def get_secret(self, service: str, key: str) -> str | None:
        raw = self._raw_get(service, key)
        if raw is None:
            return None
        if not raw.startswith(_CHUNK_HEADER_PREFIX):
            return raw

        count_str = raw[len(_CHUNK_HEADER_PREFIX) :].strip()
        try:
            count = int(count_str)
        except ValueError:
            return None

        parts: list[str] = []
        for idx in range(count):
            part = self._raw_get(service, f"{key}:part:{idx}")
            if part is None:
                return None
            parts.append(part)
        return "".join(parts)

    def set_secret(self, service: str, key: str, value: str) -> None:
        # Remove any previous chunked entries first so stale tail chunks cannot linger.
        self.delete_secret(service, key)
        if len(value) <= self._chunk_size:
            self._raw_set(service, key, value)
            return

        chunks = [
            value[i : i + self._chunk_size] for i in range(0, len(value), self._chunk_size)
        ]
        for idx, chunk in enumerate(chunks):
            self._raw_set(service, f"{key}:part:{idx}", chunk)
        self._raw_set(service, key, f"{_CHUNK_HEADER_PREFIX}{len(chunks)}")

    def delete_secret(self, service: str, key: str) -> None:
        existing = self._raw_get(service, key)
        if existing is not None and existing.startswith(_CHUNK_HEADER_PREFIX):
            count_str = existing[len(_CHUNK_HEADER_PREFIX) :].strip()
            try:
                count = int(count_str)
            except ValueError:
                count = 0
            for idx in range(count):
                self._raw_delete(service, f"{key}:part:{idx}")
        self._raw_delete(service, key)

    def _raw_get(self, service: str, key: str) -> str | None:
        try:
            return keyring.get_password(service, key)
        except keyring.errors.NoKeyringError as exc:
            raise SecretBackendUnavailableError(str(exc)) from exc
        except (keyring.errors.KeyringError, OSError) as exc:
            raise SecretBackendUnavailableError(f"OS keyring read failed: {exc}") from exc
        except Exception as exc:
            raise SecretBackendUnavailableError(f"OS keyring read failed: {exc}") from exc

    def _raw_set(self, service: str, key: str, value: str) -> None:
        try:
            keyring.set_password(service, key, value)
        except keyring.errors.NoKeyringError as exc:
            raise SecretBackendUnavailableError(str(exc)) from exc
        except (keyring.errors.KeyringError, OSError) as exc:
            raise SecretBackendUnavailableError(f"OS keyring write failed: {exc}") from exc
        except Exception as exc:
            raise SecretBackendUnavailableError(f"OS keyring write failed: {exc}") from exc

    def _raw_delete(self, service: str, key: str) -> None:
        try:
            keyring.delete_password(service, key)
        except (keyring.errors.PasswordDeleteError, keyring.errors.NoKeyringError):
            return
        except Exception:
            return


@dataclass(frozen=True)
class LoginSession:
    """PKCE OAuth login session parameters presented to the user."""

    login_url: str
    state: str
    code_verifier: str
    client_id: str
    redirect_uri: str


class MicrosoftAuthBackend(Protocol):
    """Pluggable Microsoft OAuth backend (defaults to ``minecraft-launcher-lib``)."""

    def get_secure_login_data(
        self, client_id: str, redirect_uri: str
    ) -> tuple[str, str, str]:
        """Return ``(login_url, state, code_verifier)``."""
        ...

    def parse_auth_code_url(self, url: str, state: str | None) -> str:
        """Extract and validate the OAuth authorization code from the callback URL."""
        ...

    def complete_login(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        auth_code: str,
        code_verifier: str,
    ) -> dict[str, str]:
        """Exchange auth code for Minecraft profile and tokens."""
        ...

    def complete_refresh(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str | None,
        refresh_token: str,
    ) -> dict[str, str]:
        """Refresh an existing Microsoft OAuth session."""
        ...


class MinecraftLauncherLibAuthBackend:
    """Default ``MicrosoftAuthBackend`` powered by ``minecraft-launcher-lib``."""

    def get_secure_login_data(
        self, client_id: str, redirect_uri: str
    ) -> tuple[str, str, str]:
        return mll.microsoft_account.get_secure_login_data(client_id, redirect_uri)

    def parse_auth_code_url(self, url: str, state: str | None) -> str:
        return mll.microsoft_account.parse_auth_code_url(url, state)

    def complete_login(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        auth_code: str,
        code_verifier: str,
    ) -> dict[str, str]:
        resp = mll.microsoft_account.complete_login(
            client_id,
            client_secret,
            redirect_uri,
            auth_code,
            code_verifier,
        )
        return {
            "id": str(resp["id"]),
            "name": str(resp["name"]),
            "access_token": str(resp["access_token"]),
            "refresh_token": str(resp["refresh_token"]),
        }

    def complete_refresh(
        self,
        *,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str | None,
        refresh_token: str,
    ) -> dict[str, str]:
        resp = mll.microsoft_account.complete_refresh(
            client_id,
            client_secret,
            redirect_uri,
            refresh_token,
        )
        return {
            "id": str(resp["id"]),
            "name": str(resp["name"]),
            "access_token": str(resp["access_token"]),
            "refresh_token": str(resp["refresh_token"]),
        }


class AuthStore:
    """Persists account metadata in ``auth.json`` and OAuth tokens in the OS keyring.

    For Microsoft accounts, ``access_token`` and ``refresh_token`` are never written
    to ``auth.json`` unless the user explicitly enables ``allow_plaintext_fallback``
    (or sets ``MCPM_ALLOW_PLAINTEXT_AUTH=1``) on a headless system lacking a keyring.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        secret_backend: SecretBackend | None = None,
        service_name: str = KEYRING_SERVICE_NAME,
        allow_plaintext_fallback: bool | None = None,
    ) -> None:
        self.path = (path or default_auth_path()).resolve()
        self._secrets: SecretBackend = secret_backend or KeyringSecretBackend()
        self._service_name = service_name
        if allow_plaintext_fallback is None:
            self._allow_plaintext_fallback = (
                os.environ.get("MCPM_ALLOW_PLAINTEXT_AUTH", "").strip().lower()
                in ("1", "true", "yes")
            )
        else:
            self._allow_plaintext_fallback = allow_plaintext_fallback

    def load(self) -> AccountProfile | None:
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            profile = AccountProfile.model_validate(raw)
        except Exception as exc:
            raise AuthError(f"Could not read stored credentials at {self.path}: {exc}") from exc

        if profile.account_type == "offline":
            return profile.model_copy(update={"access_token": profile.access_token or "0"})

        if profile.token_storage == "keyring":
            access = self._secrets.get_secret(self._service_name, _access_key(profile.uuid)) or ""
            refresh = self._secrets.get_secret(self._service_name, _refresh_key(profile.uuid))
            return profile.model_copy(
                update={"access_token": access, "refresh_token": refresh}
            )

        # Backwards compatibility for legacy plaintext auth.json files.
        return profile

    def save(self, profile: AccountProfile) -> AccountProfile:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        # Clean up any previous keyring-backed account tokens when switching or downgrading.
        previous = self._load_metadata_only()
        if (
            previous is not None
            and previous.token_storage == "keyring"
            and (previous.uuid != profile.uuid or profile.account_type == "offline")
        ):
            self._delete_keyring_tokens(previous.uuid)

        if profile.account_type == "offline":
            stored = profile.model_copy(update={"token_storage": "none", "refresh_token": None})
            metadata: dict[str, object] = {
                "username": stored.username,
                "uuid": stored.uuid,
                "account_type": stored.account_type,
                "token_storage": "none",
                "updated_at": stored.updated_at.isoformat(),
                "expires_at": None,
            }
            self._write_json(metadata)
            return stored

        try:
            self._secrets.set_secret(
                self._service_name, _access_key(profile.uuid), profile.access_token
            )
            if profile.refresh_token:
                self._secrets.set_secret(
                    self._service_name, _refresh_key(profile.uuid), profile.refresh_token
                )
            else:
                self._secrets.delete_secret(self._service_name, _refresh_key(profile.uuid))

            metadata = {
                "username": profile.username,
                "uuid": profile.uuid,
                "account_type": profile.account_type,
                "token_storage": "keyring",
                "updated_at": profile.updated_at.isoformat(),
                "expires_at": profile.expires_at.isoformat() if profile.expires_at else None,
            }
            self._write_json(metadata)
            return profile.model_copy(update={"token_storage": "keyring"})
        except SecretBackendUnavailableError as exc:
            if not self._allow_plaintext_fallback:
                raise AuthError(
                    "No OS keyring/credential manager is available to store Microsoft tokens "
                    "securely. Enable a system secret service (Windows Credential Manager, "
                    "macOS Keychain, or Linux SecretService), or set "
                    "MCPM_ALLOW_PLAINTEXT_AUTH=1 to opt into local file storage."
                ) from exc

            stored = profile.model_copy(update={"token_storage": "file"})
            self._write_json(json.loads(stored.model_dump_json()))
            return stored

    def clear(self) -> bool:
        previous = self._load_metadata_only()
        if previous is not None and previous.token_storage == "keyring":
            self._delete_keyring_tokens(previous.uuid)
        if self.path.is_file():
            self.path.unlink()
            return True
        return False

    def _load_metadata_only(self) -> AccountProfile | None:
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return AccountProfile.model_validate(raw)
        except Exception:
            return None

    def _delete_keyring_tokens(self, account_uuid: str) -> None:
        try:
            self._secrets.delete_secret(self._service_name, _access_key(account_uuid))
            self._secrets.delete_secret(self._service_name, _refresh_key(account_uuid))
        except AuthError:
            pass

    def _write_json(self, payload: Mapping[str, object]) -> None:
        self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(self.path, 0o600)


def _access_key(account_uuid: str) -> str:
    return f"account:{account_uuid}:access_token"


def _refresh_key(account_uuid: str) -> str:
    return f"account:{account_uuid}:refresh_token"


class AuthManager:
    """Coordinates Microsoft OAuth login, token refresh, and offline dev accounts."""

    def __init__(
        self,
        *,
        store: AuthStore | None = None,
        backend: MicrosoftAuthBackend | None = None,
    ) -> None:
        self._store = store or AuthStore()
        self._backend: MicrosoftAuthBackend = backend or MinecraftLauncherLibAuthBackend()

    @property
    def store(self) -> AuthStore:
        return self._store

    def get_active_account(self) -> AccountProfile | None:
        return self._store.load()

    def logout(self) -> bool:
        return self._store.clear()

    def save_offline_account(self, username: str) -> AccountProfile:
        profile = self.create_offline_account(username)
        return self._store.save(profile)

    @staticmethod
    def create_offline_account(username: str) -> AccountProfile:
        cleaned = username.strip()
        if not cleaned:
            raise AuthError("Offline username cannot be empty")
        return AccountProfile(
            username=cleaned,
            uuid=offline_uuid(cleaned),
            account_type="offline",
            access_token="0",
            token_storage="none",
        )

    def start_microsoft_login(
        self,
        *,
        client_id: str | None = None,
        redirect_uri: str | None = None,
    ) -> LoginSession:
        resolved_client_id = client_id or os.environ.get("MCPM_MS_CLIENT_ID")
        if not resolved_client_id:
            raise AuthError(
                "Microsoft OAuth requires an Azure App client ID. "
                "Pass --client-id <id> or set MCPM_MS_CLIENT_ID, "
                "or use --offline <username> for local/dev play."
            )
        resolved_redirect = (
            redirect_uri or os.environ.get("MCPM_MS_REDIRECT_URI") or DEFAULT_REDIRECT_URI
        )
        login_url, state, code_verifier = self._backend.get_secure_login_data(
            resolved_client_id, resolved_redirect
        )
        return LoginSession(
            login_url=login_url,
            state=state,
            code_verifier=code_verifier,
            client_id=resolved_client_id,
            redirect_uri=resolved_redirect,
        )

    async def complete_microsoft_login(
        self,
        session: LoginSession,
        callback_url_or_code: str,
        *,
        client_secret: str | None = None,
    ) -> AccountProfile:
        raw = callback_url_or_code.strip()
        if not raw:
            raise AuthError("Authorization callback URL or code cannot be empty")

        try:
            if raw.startswith(("http://", "https://")):
                auth_code = self._backend.parse_auth_code_url(raw, session.state)
            else:
                auth_code = raw

            resolved_secret = client_secret or os.environ.get("MCPM_MS_CLIENT_SECRET")
            data = await asyncio.to_thread(
                self._backend.complete_login,
                client_id=session.client_id,
                client_secret=resolved_secret,
                redirect_uri=session.redirect_uri,
                auth_code=auth_code,
                code_verifier=session.code_verifier,
            )
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"Microsoft login failed: {exc}") from exc

        now = datetime.now(UTC)
        profile = AccountProfile(
            username=data["name"],
            uuid=data["id"],
            account_type="microsoft",
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            updated_at=now,
            expires_at=now + timedelta(hours=_DEFAULT_TOKEN_TTL_HOURS),
        )
        return self._store.save(profile)

    async def ensure_valid_account(
        self,
        *,
        offline_username: str | None = None,
        client_id: str | None = None,
        redirect_uri: str | None = None,
        client_secret: str | None = None,
        force_refresh: bool = False,
    ) -> AccountProfile:
        """Resolve an account ready for launching, refreshing expired Microsoft tokens."""
        if offline_username is not None:
            return self.create_offline_account(offline_username)

        profile = self._store.load()
        if profile is None:
            raise AuthError(
                "No signed-in Minecraft account found. "
                "Run 'mcpm auth login' or pass '--offline <username>'."
            )

        if profile.account_type == "offline":
            return profile

        if not force_refresh and not profile.is_expired() and profile.access_token:
            return profile

        if not profile.refresh_token:
            raise AuthError(
                "Saved Microsoft token expired or missing from keyring and has no refresh token. "
                "Run 'mcpm auth login' to sign in again."
            )

        resolved_client_id = client_id or os.environ.get("MCPM_MS_CLIENT_ID")
        if not resolved_client_id:
            raise AuthError(
                "Saved Microsoft token needs refresh, but MCPM_MS_CLIENT_ID is not set. "
                "Set MCPM_MS_CLIENT_ID or run 'mcpm auth login'."
            )
        resolved_redirect = (
            redirect_uri or os.environ.get("MCPM_MS_REDIRECT_URI") or DEFAULT_REDIRECT_URI
        )
        resolved_secret = client_secret or os.environ.get("MCPM_MS_CLIENT_SECRET")

        try:
            data = await asyncio.to_thread(
                self._backend.complete_refresh,
                client_id=resolved_client_id,
                client_secret=resolved_secret,
                redirect_uri=resolved_redirect,
                refresh_token=profile.refresh_token,
            )
        except Exception as exc:
            raise AuthError(
                f"Failed to refresh Microsoft token ({exc}). Run 'mcpm auth login' again."
            ) from exc

        now = datetime.now(UTC)
        refreshed = AccountProfile(
            username=data["name"],
            uuid=data["id"],
            account_type="microsoft",
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token") or profile.refresh_token,
            updated_at=now,
            expires_at=now + timedelta(hours=_DEFAULT_TOKEN_TTL_HOURS),
        )
        return self._store.save(refreshed)
