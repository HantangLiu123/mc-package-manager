"""Minecraft Forge ``LoaderProvider`` implementation."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx

from mcpm.core.exceptions import LoaderError
from mcpm.core.loaders.base import LoaderArtifact, LoaderProvider, LoaderVersion
from mcpm.core.models.common import FileHashes, InstallSide, ModLoader
from mcpm.core.solver.versions import ModVersion
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

FORGE_PROMOTIONS_URL = (
    "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
)
FORGE_MAVEN_BASE = "https://maven.minecraftforge.net/net/minecraftforge/forge"


class ForgeLoaderProvider(LoaderProvider):
    """Async ``LoaderProvider`` backed by Forge promotions JSON and Maven metadata."""

    def __init__(
        self,
        *,
        promotions_url: str = FORGE_PROMOTIONS_URL,
        maven_base_url: str = FORGE_MAVEN_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._promotions_url = promotions_url
        self._maven_base = maven_base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def loader_type(self) -> ModLoader:
        return ModLoader.FORGE

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def list_versions(
        self,
        mc_version: str,
        *,
        stable_only: bool = False,
    ) -> list[LoaderVersion]:
        promos = await self._fetch_promotions()
        recommended_ver = promos.get(f"{mc_version}-recommended")
        latest_ver = promos.get(f"{mc_version}-latest")

        raw_versions = await self._fetch_maven_versions(mc_version)
        for candidate in (recommended_ver, latest_ver):
            if candidate and candidate not in raw_versions:
                raw_versions.append(candidate)

        raw_versions = list(dict.fromkeys(raw_versions))
        raw_versions.sort(key=ModVersion.parse, reverse=True)

        versions: list[LoaderVersion] = []
        for ver_str in raw_versions:
            is_recommended = recommended_ver is not None and ver_str == recommended_ver
            stable = is_recommended or (recommended_ver is None and ver_str == latest_ver) or True
            if stable_only and not stable:
                continue
            versions.append(
                LoaderVersion(
                    loader=ModLoader.FORGE,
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
        full_ver = f"{mc_version}-{loader_version}"
        filename = f"forge-{full_ver}-installer.jar"
        url = f"{self._maven_base}/{full_ver}/{filename}"
        sha1 = await self._fetch_sha1(f"{url}.sha1")
        return LoaderArtifact(
            loader=ModLoader.FORGE,
            version=loader_version,
            minecraft_version=mc_version,
            side=side,
            artifact_kind="installer_jar",
            filename=filename,
            url=url,
            hashes=FileHashes(sha1=sha1),
            profile_id=f"{mc_version}-forge-{loader_version}",
        )

    async def _fetch_promotions(self) -> dict[str, str]:
        try:
            response = await self._client.get(self._promotions_url)
        except httpx.HTTPError as exc:
            raise LoaderError(f"Forge promotions network error: {exc}") from exc
        if response.status_code >= 400:
            raise LoaderError(
                f"Forge promotions API error {response.status_code}: {response.text}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise LoaderError("Invalid JSON from Forge promotions API") from exc
        raw_promos = payload.get("promos") if isinstance(payload, dict) else None
        if not isinstance(raw_promos, dict):
            return {}
        return {str(k): str(v) for k, v in raw_promos.items() if v is not None}

    async def _fetch_maven_versions(self, mc_version: str) -> list[str]:
        metadata_url = f"{self._maven_base}/maven-metadata.xml"
        try:
            response = await self._client.get(metadata_url)
        except httpx.HTTPError:
            return []
        if response.status_code != 200:
            return []

        try:
            root = ET.fromstring(response.text)
        except ET.ParseError:
            return []

        prefix = f"{mc_version}-"
        found: list[str] = []
        for elem in root.findall(".//version"):
            if elem.text and elem.text.startswith(prefix):
                forge_ver = elem.text[len(prefix) :].strip()
                if forge_ver:
                    found.append(forge_ver)
        return found

    async def _fetch_sha1(self, url: str) -> str | None:
        try:
            response = await self._client.get(url)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        token = response.text.strip().split()[0].lower() if response.text.strip() else ""
        if len(token) == 40 and all(c in "0123456789abcdef" for c in token):
            return token
        return None
