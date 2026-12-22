"""Fabric Meta API v2 ``LoaderProvider`` implementation."""

from __future__ import annotations

from typing import Any

import httpx

from mcpm.core.exceptions import LoaderError
from mcpm.core.loaders.base import LoaderArtifact, LoaderProvider, LoaderVersion
from mcpm.core.models.common import InstallSide, ModLoader
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

FABRIC_META_BASE = "https://meta.fabricmc.net/v2"


class FabricLoaderProvider(LoaderProvider):
    """Async ``LoaderProvider`` backed by ``meta.fabricmc.net/v2``."""

    def __init__(
        self,
        *,
        base_url: str = FABRIC_META_BASE,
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
        return ModLoader.FABRIC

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
            raise LoaderError(f"Unexpected Fabric Meta response for Minecraft {mc_version}")

        versions: list[LoaderVersion] = []
        for idx, item in enumerate(payload):
            loader_obj = item.get("loader") if isinstance(item, dict) else None
            if not isinstance(loader_obj, dict) or not loader_obj.get("version"):
                continue
            stable = bool(loader_obj.get("stable", True))
            if stable_only and not stable:
                continue
            versions.append(
                LoaderVersion(
                    loader=ModLoader.FABRIC,
                    version=str(loader_obj["version"]),
                    minecraft_version=mc_version,
                    stable=stable,
                    recommended=(idx == 0 and stable),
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
            installer_ver = await self._latest_installer_version()
            url = (
                f"{self._base_url}/versions/loader/"
                f"{mc_version}/{loader_version}/{installer_ver}/server/jar"
            )
            return LoaderArtifact(
                loader=ModLoader.FABRIC,
                version=loader_version,
                minecraft_version=mc_version,
                side=InstallSide.SERVER,
                artifact_kind="server_jar",
                filename=(
                    f"fabric-server-mc.{mc_version}-loader.{loader_version}"
                    f"-launcher.{installer_ver}.jar"
                ),
                url=url,
                installer_version=installer_ver,
            )

        profile_id = f"fabric-loader-{loader_version}-{mc_version}"
        url = f"{self._base_url}/versions/loader/{mc_version}/{loader_version}/profile/json"
        return LoaderArtifact(
            loader=ModLoader.FABRIC,
            version=loader_version,
            minecraft_version=mc_version,
            side=side,
            artifact_kind="profile_json",
            filename=f"{profile_id}.json",
            url=url,
            profile_id=profile_id,
        )

    async def _latest_installer_version(self) -> str:
        payload = await self._get_json("/versions/installer")
        if not isinstance(payload, list) or not payload:
            raise LoaderError("Fabric Meta returned no installer versions")
        for item in payload:
            if isinstance(item, dict) and item.get("stable") and item.get("version"):
                return str(item["version"])
        first = payload[0]
        if isinstance(first, dict) and first.get("version"):
            return str(first["version"])
        raise LoaderError("Fabric Meta returned malformed installer versions")

    async def _get_json(self, path: str) -> Any:
        try:
            response = await self._client.get(path)
        except httpx.HTTPError as exc:
            raise LoaderError(f"Fabric Meta network error for {path}: {exc}") from exc
        if response.status_code >= 400:
            raise LoaderError(
                f"Fabric Meta API error {response.status_code} for {path}: {response.text}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise LoaderError(f"Invalid JSON from Fabric Meta for {path}") from exc
