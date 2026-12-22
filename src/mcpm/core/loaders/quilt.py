"""Quilt Meta API v3 ``LoaderProvider`` implementation."""

from __future__ import annotations

from typing import Any

import httpx

from mcpm.core.exceptions import LoaderError
from mcpm.core.loaders.base import LoaderArtifact, LoaderProvider, LoaderVersion
from mcpm.core.models.common import InstallSide, ModLoader
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

QUILT_META_BASE = "https://meta.quiltmc.org/v3"


class QuiltLoaderProvider(LoaderProvider):
    """Async ``LoaderProvider`` backed by ``meta.quiltmc.org/v3``."""

    def __init__(
        self,
        *,
        base_url: str = QUILT_META_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            headers={"User-Agent": user_agent},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def loader_type(self) -> ModLoader:
        return ModLoader.QUILT

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def list_versions(
        self,
        mc_version: str,
        *,
        stable_only: bool = False,
    ) -> list[LoaderVersion]:
        payload = await self._get_json(f"/versions/loader/{mc_version}")
        if not isinstance(payload, list):
            raise LoaderError(f"Unexpected Quilt Meta response for Minecraft {mc_version}")

        versions: list[LoaderVersion] = []
        recommended_assigned = False
        for item in payload:
            loader_obj = item.get("loader") if isinstance(item, dict) else None
            if not isinstance(loader_obj, dict) or not loader_obj.get("version"):
                continue
            ver_str = str(loader_obj["version"])
            lower = ver_str.lower()
            stable = "beta" not in lower and "alpha" not in lower
            if stable_only and not stable:
                continue
            is_recommended = stable and not recommended_assigned
            if is_recommended:
                recommended_assigned = True
            versions.append(
                LoaderVersion(
                    loader=ModLoader.QUILT,
                    version=ver_str,
                    minecraft_version=mc_version,
                    stable=stable,
                    recommended=is_recommended,
                )
            )
        return versions

    async def get_artifact(
        self,
        mc_version: str,
        loader_version: str,
        *,
        side: InstallSide = InstallSide.CLIENT,
    ) -> LoaderArtifact:
        if side is InstallSide.SERVER:
            installer_ver, installer_url = await self._latest_installer()
            return LoaderArtifact(
                loader=ModLoader.QUILT,
                version=loader_version,
                minecraft_version=mc_version,
                side=InstallSide.SERVER,
                artifact_kind="installer_jar",
                filename=f"quilt-installer-{installer_ver}.jar",
                url=installer_url,
                installer_version=installer_ver,
            )

        profile_id = f"quilt-loader-{loader_version}-{mc_version}"
        url = f"{self._base_url}/versions/loader/{mc_version}/{loader_version}/profile/json"
        return LoaderArtifact(
            loader=ModLoader.QUILT,
            version=loader_version,
            minecraft_version=mc_version,
            side=side,
            artifact_kind="profile_json",
            filename=f"{profile_id}.json",
            url=url,
            profile_id=profile_id,
        )

    async def _latest_installer(self) -> tuple[str, str]:
        payload = await self._get_json("/versions/installer")
        if not isinstance(payload, list) or not payload:
            raise LoaderError("Quilt Meta returned no installer versions")
        for item in payload:
            if isinstance(item, dict) and item.get("version") and item.get("url"):
                return str(item["version"]), str(item["url"])
        raise LoaderError("Quilt Meta returned malformed installer metadata")

    async def _get_json(self, path: str) -> Any:
        try:
            response = await self._client.get(path)
        except httpx.HTTPError as exc:
            raise LoaderError(f"Quilt Meta network error for {path}: {exc}") from exc
        if response.status_code >= 400:
            raise LoaderError(
                f"Quilt Meta API error {response.status_code} for {path}: {response.text}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise LoaderError(f"Invalid JSON from Quilt Meta for {path}") from exc
