"""Modrinth API v2 implementation of ``PackageSource``."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import httpx

from mcpm.core.exceptions import (
    PackageNotFoundError,
    RateLimitError,
    SourceError,
)
from mcpm.core.models.common import (
    DependencyKind,
    EnvironmentSupport,
    FileHashes,
    HashAlgorithm,
    MetadataOrigin,
    ModLoader,
    ProviderRef,
    ReleaseChannel,
    SideRequirement,
    SourceType,
)
from mcpm.core.models.package import (
    DependencySpec,
    PackageFile,
    PackageProject,
    PackageRelease,
    SearchQuery,
    SearchResult,
)
from mcpm.core.sources.base import PackageSource, SourceCapabilities

MODRINTH_API_BASE = "https://api.modrinth.com/v2"
DEFAULT_USER_AGENT = "mcpm/0.1.0 (https://github.com/mcpm)"
_BATCH_CHUNK_SIZE = 100
_VALID_LOADERS = {loader.value for loader in ModLoader}


class ModrinthSource(PackageSource):
    """Async ``PackageSource`` backed by the Modrinth v2 REST API."""

    _CAPABILITIES = SourceCapabilities(
        search=True,
        hash_lookup=True,
        supported_hash_algorithms=("sha512", "sha1"),
        batch_lookup=True,
        dependency_metadata=True,
        requires_api_key=False,
        supports_range_requests=True,
    )

    def __init__(
        self,
        *,
        base_url: str = MODRINTH_API_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        api_token: str | None = None,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        headers: dict[str, str] = {"User-Agent": user_agent}
        if api_token:
            headers["Authorization"] = api_token

        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def source_type(self) -> SourceType:
        return SourceType.MODRINTH

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._CAPABILITIES

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: SearchQuery) -> SearchResult:
        facets: list[list[str]] = [["project_type:mod"]]
        if query.game_version:
            facets.append([f"versions:{query.game_version}"])
        if query.loader:
            facets.append([f"categories:{query.loader.value}"])
        for category in query.categories:
            facets.append([f"categories:{category}"])

        params: dict[str, Any] = {
            "query": query.query,
            "facets": json.dumps(facets),
            "index": query.sort,
            "limit": query.limit,
            "offset": query.offset,
        }
        payload = await self._request_json("GET", "/search", params=params)
        hits = [_parse_search_hit(item) for item in payload.get("hits", [])]
        return SearchResult(
            source=SourceType.MODRINTH,
            query=query.query,
            hits=hits,
            total_hits=int(payload.get("total_hits", len(hits))),
            offset=int(payload.get("offset", query.offset)),
            limit=int(payload.get("limit", query.limit)),
        )

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        payload = await self._request_json(
            "GET",
            f"/project/{project_id_or_slug}",
            not_found_id=project_id_or_slug,
        )
        return _parse_project(payload)

    async def get_projects_batch(
        self, project_ids: Sequence[str]
    ) -> dict[str, PackageProject]:
        unique_ids = list(dict.fromkeys(project_ids))
        if not unique_ids:
            return {}

        results: dict[str, PackageProject] = {}
        for idx in range(0, len(unique_ids), _BATCH_CHUNK_SIZE):
            chunk = unique_ids[idx : idx + _BATCH_CHUNK_SIZE]
            payload = await self._request_json(
                "GET",
                "/projects",
                params={"ids": json.dumps(chunk)},
            )
            requested_set = set(chunk)
            for item in payload:
                project = _parse_project(item)
                if project.ref.project_id in requested_set:
                    results[project.ref.project_id] = project
                if project.slug in requested_set:
                    results[project.slug] = project
        return results

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        params: dict[str, Any] = {}
        if loader is not None:
            params["loaders"] = json.dumps([loader.value])
        if game_version is not None:
            params["game_versions"] = json.dumps([game_version])

        payload = await self._request_json(
            "GET",
            f"/project/{project_id_or_slug}/version",
            params=params,
            not_found_id=project_id_or_slug,
        )
        allowed_channels = set(channels) if channels is not None else None
        releases = [
            release
            for item in payload
            if (release := _parse_release(item)) is not None
            and (allowed_channels is None or release.channel in allowed_channels)
        ]
        releases.sort(
            key=lambda r: r.published_at or datetime.min.replace(tzinfo=None),
            reverse=True,
        )
        return releases

    async def get_release(
        self, project_id_or_slug: str, version_id: str
    ) -> PackageRelease:
        payload = await self._request_json(
            "GET",
            f"/version/{version_id}",
            not_found_id=f"{project_id_or_slug}@{version_id}",
        )
        return _parse_release(payload)

    async def lookup_by_hash(
        self,
        file_hash: str,
        algorithm: HashAlgorithm = "sha512",
    ) -> PackageRelease | None:
        if not self.capabilities.supports_hash(algorithm):
            return None
        try:
            payload = await self._request_json(
                "GET",
                f"/version_file/{file_hash.lower()}",
                params={"algorithm": algorithm},
                not_found_id=file_hash,
            )
        except PackageNotFoundError:
            return None
        return _parse_release(payload)

    async def lookup_by_hashes_batch(
        self,
        hashes: Sequence[str],
        algorithm: HashAlgorithm = "sha512",
    ) -> dict[str, PackageRelease]:
        if not hashes or not self.capabilities.supports_hash(algorithm):
            return {}

        unique_hashes = list(dict.fromkeys(h.lower() for h in hashes))
        results: dict[str, PackageRelease] = {}
        for idx in range(0, len(unique_hashes), _BATCH_CHUNK_SIZE):
            chunk = unique_hashes[idx : idx + _BATCH_CHUNK_SIZE]
            payload = await self._request_json(
                "POST",
                "/version_files",
                json_body={"hashes": chunk, "algorithm": algorithm},
            )
            for digest, item in payload.items():
                results[digest.lower()] = _parse_release(item)
        return results

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        not_found_id: str | None = None,
    ) -> Any:
        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            raise SourceError(
                f"Modrinth network error for {method} {path}: {exc}",
                source=SourceType.MODRINTH,
            ) from exc

        if response.status_code == 404:
            raise PackageNotFoundError(
                not_found_id or path,
                source=SourceType.MODRINTH,
            )
        if response.status_code == 429:
            retry_raw = response.headers.get("X-Ratelimit-Reset") or response.headers.get(
                "Retry-After"
            )
            retry_after: float | None = None
            if retry_raw:
                try:
                    retry_after = float(retry_raw)
                except ValueError:
                    retry_after = None
            raise RateLimitError(
                "Modrinth API rate limit exceeded",
                source=SourceType.MODRINTH,
                retry_after_seconds=retry_after,
            )
        if response.status_code >= 400:
            raise SourceError(
                f"Modrinth API error {response.status_code} for {method} {path}: {response.text}",
                source=SourceType.MODRINTH,
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise SourceError(
                f"Invalid JSON payload returned by Modrinth for {method} {path}",
                source=SourceType.MODRINTH,
                status_code=response.status_code,
            ) from exc


def _parse_side(raw: str | None) -> SideRequirement:
    if not raw:
        return SideRequirement.UNKNOWN
    try:
        return SideRequirement(raw.lower())
    except ValueError:
        return SideRequirement.UNKNOWN


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_optional_url(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return None


def _parse_project(data: dict[str, Any]) -> PackageProject:
    project_id = str(data["id"])
    slug = str(data.get("slug") or project_id)
    return PackageProject(
        ref=ProviderRef(
            source=SourceType.MODRINTH,
            project_id=project_id,
            slug=slug,
        ),
        slug=slug,
        name=str(data.get("title") or slug),
        summary=str(data.get("description") or ""),
        categories=[str(c) for c in data.get("categories", [])],
        environment=EnvironmentSupport(
            client=_parse_side(data.get("client_side")),
            server=_parse_side(data.get("server_side")),
        ),
        icon_url=_parse_optional_url(data.get("icon_url")),
        project_url=f"https://modrinth.com/mod/{slug}",
        source_url=_parse_optional_url(data.get("source_url")),
        downloads=data.get("downloads"),
        updated_at=_parse_datetime(data.get("updated")),
    )


def _parse_search_hit(data: dict[str, Any]) -> PackageProject:
    project_id = str(data["project_id"])
    slug = str(data.get("slug") or project_id)
    author = data.get("author")
    return PackageProject(
        ref=ProviderRef(
            source=SourceType.MODRINTH,
            project_id=project_id,
            slug=slug,
        ),
        slug=slug,
        name=str(data.get("title") or slug),
        summary=str(data.get("description") or ""),
        authors=[str(author)] if author else [],
        categories=[str(c) for c in data.get("categories", [])],
        environment=EnvironmentSupport(
            client=_parse_side(data.get("client_side")),
            server=_parse_side(data.get("server_side")),
        ),
        icon_url=_parse_optional_url(data.get("icon_url")),
        project_url=f"https://modrinth.com/mod/{slug}",
        downloads=data.get("downloads"),
        updated_at=_parse_datetime(data.get("date_modified")),
    )


def _parse_release(data: dict[str, Any]) -> PackageRelease:
    project_id = str(data["project_id"])
    version_id = str(data["id"])

    raw_channel = str(data.get("version_type") or "release").lower()
    try:
        channel = ReleaseChannel(raw_channel)
    except ValueError:
        channel = ReleaseChannel.RELEASE

    loaders = [
        ModLoader(loader.lower())
        for loader in data.get("loaders", [])
        if str(loader).lower() in _VALID_LOADERS
    ]

    files: list[PackageFile] = []
    for file_item in data.get("files", []):
        raw_hashes = file_item.get("hashes") or {}
        files.append(
            PackageFile(
                filename=str(file_item["filename"]),
                url=str(file_item["url"]),
                size=int(file_item.get("size", 0)),
                hashes=FileHashes(
                    sha512=raw_hashes.get("sha512"),
                    sha1=raw_hashes.get("sha1"),
                ),
                primary=bool(file_item.get("primary", False)),
            )
        )

    dependencies: list[DependencySpec] = []
    for dep in data.get("dependencies", []):
        dep_project_id = dep.get("project_id")
        if not dep_project_id:
            continue
        raw_kind = str(dep.get("dependency_type") or "required").lower()
        try:
            kind = DependencyKind(raw_kind)
        except ValueError:
            continue
        dependencies.append(
            DependencySpec(
                project_ref=ProviderRef(
                    source=SourceType.MODRINTH,
                    project_id=str(dep_project_id),
                    version_id=str(dep["version_id"]) if dep.get("version_id") else None,
                ),
                kind=kind,
                origin=MetadataOrigin.PLATFORM_API,
            )
        )

    return PackageRelease(
        ref=ProviderRef(
            source=SourceType.MODRINTH,
            project_id=project_id,
            version_id=version_id,
        ),
        version_number=str(data["version_number"]),
        name=data.get("name"),
        channel=channel,
        game_versions=[str(gv) for gv in data.get("game_versions", [])],
        loaders=loaders,
        files=files,
        dependencies=dependencies,
        published_at=_parse_datetime(data.get("date_published")),
        changelog=data.get("changelog"),
    )
