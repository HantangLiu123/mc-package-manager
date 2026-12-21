"""CurseForge Core API v1 implementation of ``PackageSource``."""

from __future__ import annotations

import asyncio
import os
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
    SearchSort,
)
from mcpm.core.sources.base import PackageSource, SourceCapabilities
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

CURSEFORGE_API_BASE = "https://api.curseforge.com/v1"
CURSEFORGE_MINECRAFT_GAME_ID = 432
CURSEFORGE_MODS_CLASS_ID = 6
_BATCH_CHUNK_SIZE = 100

_LOADER_TO_CF_ID: dict[ModLoader, int] = {
    ModLoader.FORGE: 1,
    ModLoader.FABRIC: 4,
    ModLoader.QUILT: 5,
    ModLoader.NEOFORGE: 6,
}

_SORT_TO_CF_FIELD: dict[SearchSort, int] = {
    "relevance": 1,
    "downloads": 6,
    "updated": 3,
    "newest": 11,
}

_RELEASE_TYPE_TO_CHANNEL: dict[int, ReleaseChannel] = {
    1: ReleaseChannel.RELEASE,
    2: ReleaseChannel.BETA,
    3: ReleaseChannel.ALPHA,
}

_RELATION_TO_DEP_KIND: dict[int, DependencyKind] = {
    1: DependencyKind.EMBEDDED,
    2: DependencyKind.OPTIONAL,
    3: DependencyKind.REQUIRED,
    5: DependencyKind.INCOMPATIBLE,
    6: DependencyKind.EMBEDDED,
}

_VALID_LOADERS = {loader.value for loader in ModLoader}


class CurseForgeSource(PackageSource):
    """Async ``PackageSource`` backed by the CurseForge Core API v1."""

    _CAPABILITIES = SourceCapabilities(
        search=True,
        hash_lookup=True,
        supported_hash_algorithms=("murmur2",),
        batch_lookup=True,
        dependency_metadata=True,
        requires_api_key=True,
        supports_range_requests=True,
    )

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = CURSEFORGE_API_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = api_key if api_key is not None else os.environ.get("CURSEFORGE_API_KEY")
        if not resolved_key:
            raise SourceError(
                "CurseForge API key is required (pass api_key or set CURSEFORGE_API_KEY)",
                source=SourceType.CURSEFORGE,
            )

        headers = {
            "x-api-key": resolved_key,
            "Accept": "application/json",
            "User-Agent": user_agent,
        }
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def source_type(self) -> SourceType:
        return SourceType.CURSEFORGE

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._CAPABILITIES

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: SearchQuery) -> SearchResult:
        params: dict[str, Any] = {
            "gameId": CURSEFORGE_MINECRAFT_GAME_ID,
            "classId": CURSEFORGE_MODS_CLASS_ID,
            "searchFilter": query.query,
            "sortField": _SORT_TO_CF_FIELD.get(query.sort, 1),
            "sortOrder": "desc",
            "pageSize": min(query.limit, 50),
            "index": query.offset,
        }
        if query.game_version:
            params["gameVersion"] = query.game_version
        if query.loader and query.loader in _LOADER_TO_CF_ID:
            params["modLoaderType"] = _LOADER_TO_CF_ID[query.loader]

        payload = await self._request_json("GET", "/mods/search", params=params)
        raw_hits = payload.get("data") or []
        pagination = payload.get("pagination") or {}
        hits = [_parse_mod(item) for item in raw_hits]
        return SearchResult(
            source=SourceType.CURSEFORGE,
            query=query.query,
            hits=hits,
            total_hits=int(pagination.get("totalCount", len(hits))),
            offset=int(pagination.get("index", query.offset)),
            limit=int(pagination.get("pageSize", query.limit)),
        )

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        cleaned = project_id_or_slug.strip()
        if cleaned.isdigit():
            payload = await self._request_json(
                "GET",
                f"/mods/{cleaned}",
                not_found_id=cleaned,
            )
            data = payload.get("data")
            if not isinstance(data, dict):
                raise PackageNotFoundError(cleaned, source=SourceType.CURSEFORGE)
            return _parse_mod(data)

        payload = await self._request_json(
            "GET",
            "/mods/search",
            params={
                "gameId": CURSEFORGE_MINECRAFT_GAME_ID,
                "classId": CURSEFORGE_MODS_CLASS_ID,
                "slug": cleaned,
            },
        )
        for item in payload.get("data") or []:
            if str(item.get("slug", "")).lower() == cleaned.lower():
                return _parse_mod(item)
        raise PackageNotFoundError(cleaned, source=SourceType.CURSEFORGE)

    async def get_projects_batch(
        self, project_ids: Sequence[str]
    ) -> dict[str, PackageProject]:
        unique_ids = list(dict.fromkeys(project_ids))
        if not unique_ids:
            return {}

        numeric_ids = [pid for pid in unique_ids if pid.isdigit()]
        slugs = [pid for pid in unique_ids if not pid.isdigit()]
        results: dict[str, PackageProject] = {}

        for idx in range(0, len(numeric_ids), _BATCH_CHUNK_SIZE):
            chunk = numeric_ids[idx : idx + _BATCH_CHUNK_SIZE]
            payload = await self._request_json(
                "POST",
                "/mods",
                json_body={"modIds": [int(pid) for pid in chunk]},
            )
            requested = set(chunk)
            for item in payload.get("data") or []:
                project = _parse_mod(item)
                if project.ref.project_id in requested:
                    results[project.ref.project_id] = project

        if slugs:
            async def _fetch_slug(slug: str) -> tuple[str, PackageProject | None]:
                try:
                    return slug, await self.get_project(slug)
                except PackageNotFoundError:
                    return slug, None

            slug_results = await asyncio.gather(*(_fetch_slug(s) for s in slugs))
            for slug, slug_project in slug_results:
                if slug_project is not None:
                    results[slug] = slug_project

        return results

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        mod_id = project_id_or_slug.strip()
        if not mod_id.isdigit():
            project = await self.get_project(mod_id)
            mod_id = project.ref.project_id

        params: dict[str, Any] = {"pageSize": 50}
        if game_version is not None:
            params["gameVersion"] = game_version
        if loader is not None and loader in _LOADER_TO_CF_ID:
            params["modLoaderType"] = _LOADER_TO_CF_ID[loader]

        payload = await self._request_json(
            "GET",
            f"/mods/{mod_id}/files",
            params=params,
            not_found_id=mod_id,
        )
        allowed_channels = set(channels) if channels is not None else None
        releases = [
            release
            for item in payload.get("data") or []
            if (release := _parse_file(item, fallback_loader=loader)) is not None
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
        mod_id = project_id_or_slug.strip()
        if not mod_id.isdigit():
            project = await self.get_project(mod_id)
            mod_id = project.ref.project_id

        payload = await self._request_json(
            "GET",
            f"/mods/{mod_id}/files/{version_id}",
            not_found_id=f"{mod_id}@{version_id}",
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PackageNotFoundError(f"{mod_id}@{version_id}", source=SourceType.CURSEFORGE)
        return _parse_file(data)

    async def lookup_by_hash(
        self,
        file_hash: str,
        algorithm: HashAlgorithm = "murmur2",
    ) -> PackageRelease | None:
        if not self.capabilities.supports_hash(algorithm):
            return None
        matches = await self.lookup_by_hashes_batch([file_hash], algorithm=algorithm)
        return matches.get(str(file_hash).strip())

    async def lookup_by_hashes_batch(
        self,
        hashes: Sequence[str],
        algorithm: HashAlgorithm = "murmur2",
    ) -> dict[str, PackageRelease]:
        if not hashes or not self.capabilities.supports_hash(algorithm):
            return {}

        fingerprints: list[int] = []
        for raw_hash in dict.fromkeys(str(h).strip() for h in hashes):
            try:
                fingerprints.append(int(raw_hash))
            except ValueError:
                continue

        if not fingerprints:
            return {}

        results: dict[str, PackageRelease] = {}
        for idx in range(0, len(fingerprints), _BATCH_CHUNK_SIZE):
            chunk = fingerprints[idx : idx + _BATCH_CHUNK_SIZE]
            payload = await self._request_json(
                "POST",
                f"/fingerprints/{CURSEFORGE_MINECRAFT_GAME_ID}",
                json_body={"fingerprints": chunk},
            )
            data = payload.get("data") or {}
            for match in data.get("exactMatches") or []:
                file_obj = match.get("file")
                if not isinstance(file_obj, dict):
                    continue
                fp = file_obj.get("fileFingerprint")
                if fp is None:
                    continue
                results[str(fp)] = _parse_file(file_obj)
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
                f"CurseForge network error for {method} {path}: {exc}",
                source=SourceType.CURSEFORGE,
            ) from exc

        if response.status_code == 404:
            raise PackageNotFoundError(
                not_found_id or path,
                source=SourceType.CURSEFORGE,
            )
        if response.status_code in (401, 403):
            raise SourceError(
                f"CurseForge API authentication failed ({response.status_code}); "
                "check your CURSEFORGE_API_KEY",
                source=SourceType.CURSEFORGE,
                status_code=response.status_code,
            )
        if response.status_code == 429:
            retry_raw = response.headers.get("Retry-After")
            retry_after: float | None = None
            if retry_raw:
                try:
                    retry_after = float(retry_raw)
                except ValueError:
                    retry_after = None
            raise RateLimitError(
                "CurseForge API rate limit exceeded",
                source=SourceType.CURSEFORGE,
                retry_after_seconds=retry_after,
            )
        if response.status_code >= 400:
            raise SourceError(
                f"CurseForge API error {response.status_code} for {method} {path}: {response.text}",
                source=SourceType.CURSEFORGE,
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise SourceError(
                f"Invalid JSON payload returned by CurseForge for {method} {path}",
                source=SourceType.CURSEFORGE,
                status_code=response.status_code,
            ) from exc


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


def _parse_mod(data: dict[str, Any]) -> PackageProject:
    project_id = str(data["id"])
    slug = str(data.get("slug") or project_id)
    links = data.get("links") or {}
    logo = data.get("logo") or {}
    authors = [
        str(author["name"])
        for author in data.get("authors") or []
        if isinstance(author, dict) and author.get("name")
    ]
    categories = [
        str(cat.get("slug") or cat.get("name"))
        for cat in data.get("categories") or []
        if isinstance(cat, dict) and (cat.get("slug") or cat.get("name"))
    ]
    downloads_raw = data.get("downloadCount")
    downloads = int(downloads_raw) if downloads_raw is not None else None

    return PackageProject(
        ref=ProviderRef(
            source=SourceType.CURSEFORGE,
            project_id=project_id,
            slug=slug,
        ),
        slug=slug,
        name=str(data.get("name") or slug),
        summary=str(data.get("summary") or ""),
        authors=authors,
        categories=categories,
        icon_url=_parse_optional_url(logo.get("thumbnailUrl") or logo.get("url")),
        project_url=_parse_optional_url(links.get("websiteUrl"))
        or f"https://www.curseforge.com/minecraft/mc-mods/{slug}",
        source_url=_parse_optional_url(links.get("sourceUrl")),
        downloads=downloads,
        updated_at=_parse_datetime(data.get("dateModified") or data.get("dateReleased")),
    )


def _parse_file(
    data: dict[str, Any],
    *,
    fallback_loader: ModLoader | None = None,
) -> PackageRelease:
    project_id = str(data["modId"])
    version_id = str(data["id"])
    filename = str(data.get("fileName") or f"{project_id}-{version_id}.jar")
    display_name = str(data.get("displayName") or filename)

    release_type = int(data.get("releaseType", 1))
    channel = _RELEASE_TYPE_TO_CHANNEL.get(release_type, ReleaseChannel.RELEASE)

    game_versions: list[str] = []
    loaders: list[ModLoader] = []
    has_client = False
    has_server = False

    for entry in data.get("gameVersions") or []:
        text = str(entry).strip()
        lower = text.lower()
        if lower in _VALID_LOADERS:
            loader = ModLoader(lower)
            if loader not in loaders:
                loaders.append(loader)
        elif lower == "client":
            has_client = True
        elif lower == "server":
            has_server = True
        elif text and text[0].isdigit():
            game_versions.append(text)

    if not loaders and fallback_loader is not None:
        loaders.append(fallback_loader)

    if has_client or has_server:
        environment = EnvironmentSupport(
            client=SideRequirement.REQUIRED if has_client else SideRequirement.UNSUPPORTED,
            server=SideRequirement.REQUIRED if has_server else SideRequirement.UNSUPPORTED,
        )
    else:
        environment = EnvironmentSupport()

    sha1: str | None = None
    for hash_entry in data.get("hashes") or []:
        if isinstance(hash_entry, dict) and hash_entry.get("algo") == 1 and hash_entry.get("value"):
            sha1 = str(hash_entry["value"])

    fp_raw = data.get("fileFingerprint")
    murmur2 = int(fp_raw) if fp_raw is not None else None
    hashes = FileHashes(sha1=sha1, murmur2=murmur2)

    files: list[PackageFile] = []
    download_url = _parse_optional_url(data.get("downloadUrl"))
    if download_url is not None:
        files.append(
            PackageFile(
                filename=filename,
                url=download_url,
                size=int(data.get("fileLength", 0)),
                hashes=hashes,
                primary=True,
            )
        )

    dependencies: list[DependencySpec] = []
    for dep in data.get("dependencies") or []:
        dep_mod_id = dep.get("modId")
        relation = dep.get("relationType")
        if dep_mod_id is None or relation not in _RELATION_TO_DEP_KIND:
            continue
        dependencies.append(
            DependencySpec(
                project_ref=ProviderRef(
                    source=SourceType.CURSEFORGE,
                    project_id=str(dep_mod_id),
                ),
                kind=_RELATION_TO_DEP_KIND[relation],
                origin=MetadataOrigin.PLATFORM_API,
            )
        )

    version_number = _extract_version_number(filename, display_name, version_id)

    return PackageRelease(
        ref=ProviderRef(
            source=SourceType.CURSEFORGE,
            project_id=project_id,
            version_id=version_id,
        ),
        version_number=version_number,
        name=display_name,
        channel=channel,
        game_versions=game_versions,
        loaders=loaders,
        files=files,
        dependencies=dependencies,
        environment=environment,
        published_at=_parse_datetime(data.get("fileDate")),
    )


def _extract_version_number(filename: str, display_name: str, fallback_id: str) -> str:
    """Derive a clean version string from a CurseForge fileName (e.g. 'sodium-fabric-0.6.5.jar')."""
    stem = filename[:-4] if filename.lower().endswith(".jar") else filename
    for sep in ("-", "_"):
        parts = stem.split(sep)
        for idx, part in enumerate(parts):
            cleaned = part.lstrip("vV")
            if cleaned and cleaned[0].isdigit():
                return sep.join(parts[idx:])
    return display_name.strip() or fallback_id
