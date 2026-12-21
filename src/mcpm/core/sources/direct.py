"""Direct HTTP/HTTPS URL implementation of ``PackageSource``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse

import httpx

from mcpm.core.exceptions import PackageNotFoundError, SourceError
from mcpm.core.models.common import (
    FileHashes,
    ModLoader,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)
from mcpm.core.models.package import PackageFile, PackageProject, PackageRelease
from mcpm.core.sources.base import PackageSource, SourceCapabilities
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

_CONTENT_DISPOSITION_FILENAME_RE = re.compile(r'filename="?([^";]+)"?', re.IGNORECASE)
_VERSION_IN_NAME_RE = re.compile(r"[-_]v?(\d+(?:\.\d+)+(?:[-+._][0-9a-zA-Z.-]+)?)")


class DirectUrlSource(PackageSource):
    """Async ``PackageSource`` for direct ``.jar`` download URLs."""

    _CAPABILITIES = SourceCapabilities(
        search=False,
        hash_lookup=False,
        supported_hash_algorithms=(),
        batch_lookup=False,
        dependency_metadata=False,
        requires_api_key=False,
        supports_range_requests=True,
    )

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def source_type(self) -> SourceType:
        return SourceType.DIRECT

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._CAPABILITIES

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        url = _validate_url(project_id_or_slug)
        filename = _filename_from_url(url)
        slug = _slug_from_filename(filename)
        return PackageProject(
            ref=ProviderRef(
                source=SourceType.DIRECT,
                project_id=url,
                slug=slug,
            ),
            slug=slug,
            name=slug,
            project_url=url,
        )

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        url = _validate_url(project_id_or_slug)
        filename = _filename_from_url(url)
        size = 0
        etag: str | None = None

        try:
            response = await self._client.head(url)
            if response.status_code == 404:
                raise PackageNotFoundError(url, source=SourceType.DIRECT)
            if response.status_code >= 500:
                raise SourceError(
                    f"Direct URL server error {response.status_code} for {url}",
                    source=SourceType.DIRECT,
                    status_code=response.status_code,
                )
            if response.status_code < 400:
                content_length = response.headers.get("Content-Length")
                if content_length and content_length.isdigit():
                    size = int(content_length)
                disposition = response.headers.get("Content-Disposition")
                if disposition:
                    match = _CONTENT_DISPOSITION_FILENAME_RE.search(disposition)
                    if match:
                        filename = match.group(1).strip()
                raw_etag = response.headers.get("ETag")
                if raw_etag:
                    etag = raw_etag.strip().strip('"').removeprefix("W/").strip('"')
        except httpx.HTTPError as exc:
            raise SourceError(
                f"Direct URL network error for {url}: {exc}",
                source=SourceType.DIRECT,
            ) from exc

        version_id = etag or hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        version_number = _extract_version(filename)
        slug = _slug_from_filename(filename)

        release = PackageRelease(
            ref=ProviderRef(
                source=SourceType.DIRECT,
                project_id=url,
                slug=slug,
                version_id=version_id,
            ),
            version_number=version_number,
            name=filename,
            channel=ReleaseChannel.RELEASE,
            game_versions=[game_version] if game_version else [],
            loaders=[loader] if loader else list(ModLoader),
            files=[
                PackageFile(
                    filename=filename,
                    url=url,
                    size=size,
                    hashes=FileHashes(),
                    primary=True,
                )
            ],
        )
        return [release]

    async def get_release(
        self, project_id_or_slug: str, version_id: str
    ) -> PackageRelease:
        releases = await self.get_releases(project_id_or_slug)
        return releases[0]


def _validate_url(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned.startswith(("http://", "https://")):
        raise PackageNotFoundError(raw, source=SourceType.DIRECT)
    return cleaned


def _filename_from_url(url: str) -> str:
    parsed = urlparse(url)
    name = unquote(PurePosixPath(parsed.path).name)
    if not name:
        return "mod.jar"
    return name


def _slug_from_filename(filename: str) -> str:
    stem = filename[:-4] if filename.lower().endswith(".jar") else filename
    match = _VERSION_IN_NAME_RE.search(stem)
    base = stem[: match.start()] if match and match.start() > 0 else stem
    cleaned = re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-")
    return cleaned or "direct-mod"


def _extract_version(filename: str) -> str:
    stem = filename[:-4] if filename.lower().endswith(".jar") else filename
    match = _VERSION_IN_NAME_RE.search(stem)
    if match:
        return match.group(1)
    return "0.0.0"
