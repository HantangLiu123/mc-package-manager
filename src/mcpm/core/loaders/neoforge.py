"""NeoForge Maven API ``LoaderProvider`` implementation."""

from __future__ import annotations

import httpx

from mcpm.core.exceptions import LoaderError
from mcpm.core.loaders.base import LoaderArtifact, LoaderProvider, LoaderVersion
from mcpm.core.models.common import FileHashes, InstallSide, ModLoader
from mcpm.core.solver.versions import ModVersion
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

NEOFORGE_MAVEN_BASE = "https://maven.neoforged.net"


class NeoForgeLoaderProvider(LoaderProvider):
    """Async ``LoaderProvider`` backed by ``maven.neoforged.net``."""

    def __init__(
        self,
        *,
        base_url: str = NEOFORGE_MAVEN_BASE,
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
        return ModLoader.NEOFORGE

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def list_versions(
        self,
        mc_version: str,
        *,
        stable_only: bool = False,
    ) -> list[LoaderVersion]:
        prefix = _neoforge_prefix_for_mc(mc_version)
        if prefix is None:
            return []

        try:
            response = await self._client.get(
                "/api/maven/versions/releases/net/neoforged/neoforge"
            )
        except httpx.HTTPError as exc:
            raise LoaderError(f"NeoForge Maven network error: {exc}") from exc
        if response.status_code >= 400:
            raise LoaderError(
                f"NeoForge Maven API error {response.status_code}: {response.text}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise LoaderError("Invalid JSON from NeoForge Maven API") from exc

        raw_versions = payload.get("versions") if isinstance(payload, dict) else None
        if not isinstance(raw_versions, list):
            return []

        matched = [
            str(v)
            for v in raw_versions
            if isinstance(v, str) and v.startswith(prefix)
        ]
        matched.sort(key=ModVersion.parse, reverse=True)

        versions: list[LoaderVersion] = []
        recommended_assigned = False
        for ver_str in matched:
            lower = ver_str.lower()
            stable = "beta" not in lower and "alpha" not in lower
            if stable_only and not stable:
                continue
            is_recommended = stable and not recommended_assigned
            if is_recommended:
                recommended_assigned = True
            versions.append(
                LoaderVersion(
                    loader=ModLoader.NEOFORGE,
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
        rel_path = (
            f"/releases/net/neoforged/neoforge/{loader_version}/"
            f"neoforge-{loader_version}-installer.jar"
        )
        url = f"{self._base_url}{rel_path}"
        hashes = await self._fetch_sidecar_hashes(rel_path)
        return LoaderArtifact(
            loader=ModLoader.NEOFORGE,
            version=loader_version,
            minecraft_version=mc_version,
            side=side,
            artifact_kind="installer_jar",
            filename=f"neoforge-{loader_version}-installer.jar",
            url=url,
            hashes=hashes,
            profile_id=f"neoforge-{loader_version}",
        )

    async def _fetch_sidecar_hashes(self, rel_path: str) -> FileHashes:
        sha512 = await self._fetch_checksum(f"{rel_path}.sha512", expected_len=128)
        sha1 = await self._fetch_checksum(f"{rel_path}.sha1", expected_len=40)
        return FileHashes(sha512=sha512, sha1=sha1)

    async def _fetch_checksum(self, path: str, *, expected_len: int) -> str | None:
        try:
            response = await self._client.get(path)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        token = response.text.strip().split()[0].lower() if response.text.strip() else ""
        if len(token) == expected_len and all(c in "0123456789abcdef" for c in token):
            return token
        return None


def _neoforge_prefix_for_mc(mc_version: str) -> str | None:
    """Map a Minecraft version like ``1.21.4`` (or ``1.21``) to NeoForge's ``21.4.`` prefix."""
    parts = mc_version.strip().split(".")
    if len(parts) < 2 or parts[0] != "1":
        return None
    if not parts[1].isdigit():
        return None
    minor = parts[1]
    patch = parts[2] if len(parts) >= 3 and parts[2].isdigit() else "0"
    return f"{minor}.{patch}."
