"""GitHub Releases API implementation of ``PackageSource``."""

from __future__ import annotations

import os
import re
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
    FileHashes,
    ModLoader,
    ProviderRef,
    ReleaseChannel,
    SourceType,
)
from mcpm.core.models.package import (
    PackageFile,
    PackageProject,
    PackageRelease,
    SearchQuery,
    SearchResult,
)
from mcpm.core.sources.base import PackageSource, SourceCapabilities
from mcpm.core.sources.modrinth import DEFAULT_USER_AGENT

GITHUB_API_BASE = "https://api.github.com"
_MC_VERSION_RE = re.compile(r"(?<!\d)(1\.\d+(?:\.\d+)?)(?!\d)")
_EXCLUDED_JAR_SUFFIXES = (
    "-sources.jar",
    "-source.jar",
    "-javadoc.jar",
    "-dev.jar",
    "-dev-shadow.jar",
    "-api.jar",
)
# Check neoforge before forge so 'neoforge' does not trigger a 'forge' substring match.
_LOADER_PATTERNS: tuple[tuple[ModLoader, re.Pattern[str]], ...] = (
    (ModLoader.NEOFORGE, re.compile(r"(?:^|[^a-z])neoforge(?:[^a-z]|$)", re.IGNORECASE)),
    (ModLoader.FABRIC, re.compile(r"(?:^|[^a-z])fabric(?:[^a-z]|$)", re.IGNORECASE)),
    (ModLoader.QUILT, re.compile(r"(?:^|[^a-z])quilt(?:[^a-z]|$)", re.IGNORECASE)),
    (ModLoader.FORGE, re.compile(r"(?:^|[^a-z])forge(?:[^a-z]|$)", re.IGNORECASE)),
)


class GitHubReleasesSource(PackageSource):
    """Async ``PackageSource`` backed by the GitHub REST Releases API.

    Project identifiers follow ``owner/repo`` (e.g. ``CaffeineMC/sodium``).
    """

    _CAPABILITIES = SourceCapabilities(
        search=True,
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
        token: str | None = None,
        base_url: str = GITHUB_API_BASE,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_token = token if token is not None else os.environ.get("GITHUB_TOKEN")
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": user_agent,
        }
        if resolved_token:
            headers["Authorization"] = f"Bearer {resolved_token}"

        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    @property
    def source_type(self) -> SourceType:
        return SourceType.GITHUB

    @property
    def capabilities(self) -> SourceCapabilities:
        return self._CAPABILITIES

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: SearchQuery) -> SearchResult:
        terms = [query.query.strip(), "minecraft", "mod"]
        if query.loader is not None:
            terms.append(query.loader.value)
        if query.game_version:
            terms.append(query.game_version)

        sort_map = {
            "relevance": None,
            "downloads": "stars",
            "updated": "updated",
            "newest": "updated",
        }
        params: dict[str, Any] = {
            "q": " ".join(t for t in terms if t),
            "per_page": min(query.limit, 100),
            "page": (query.offset // max(1, query.limit)) + 1,
        }
        sort_val = sort_map.get(query.sort)
        if sort_val:
            params["sort"] = sort_val

        payload = await self._request_json("GET", "/search/repositories", params=params)
        hits = [_parse_repo(item) for item in payload.get("items") or []]
        return SearchResult(
            source=SourceType.GITHUB,
            query=query.query,
            hits=hits,
            total_hits=int(payload.get("total_count", len(hits))),
            offset=query.offset,
            limit=query.limit,
        )

    async def get_project(self, project_id_or_slug: str) -> PackageProject:
        owner, repo = _split_repo(project_id_or_slug)
        payload = await self._request_json(
            "GET",
            f"/repos/{owner}/{repo}",
            not_found_id=f"{owner}/{repo}",
        )
        return _parse_repo(payload)

    async def get_releases(
        self,
        project_id_or_slug: str,
        *,
        game_version: str | None = None,
        loader: ModLoader | None = None,
        channels: Sequence[ReleaseChannel] | None = None,
    ) -> list[PackageRelease]:
        owner, repo = _split_repo(project_id_or_slug)
        full_name = f"{owner}/{repo}"
        payload = await self._request_json(
            "GET",
            f"/repos/{owner}/{repo}/releases",
            params={"per_page": 50},
            not_found_id=full_name,
        )
        allowed_channels = set(channels) if channels is not None else None
        releases: list[PackageRelease] = []

        for item in payload:
            if item.get("draft"):
                continue
            release = _parse_release(
                full_name,
                item,
                requested_game_version=game_version,
                requested_loader=loader,
            )
            if release is None:
                continue
            if allowed_channels is not None and release.channel not in allowed_channels:
                continue
            if game_version is not None and game_version not in release.game_versions:
                continue
            if loader is not None and loader not in release.loaders:
                continue
            releases.append(release)

        releases.sort(
            key=lambda r: r.published_at or datetime.min.replace(tzinfo=None),
            reverse=True,
        )
        return releases

    async def get_release(
        self, project_id_or_slug: str, version_id: str
    ) -> PackageRelease:
        owner, repo = _split_repo(project_id_or_slug)
        full_name = f"{owner}/{repo}"
        path = (
            f"/repos/{owner}/{repo}/releases/{version_id}"
            if version_id.isdigit()
            else f"/repos/{owner}/{repo}/releases/tags/{version_id}"
        )
        payload = await self._request_json(
            "GET",
            path,
            not_found_id=f"{full_name}@{version_id}",
        )
        release = _parse_release(full_name, payload)
        if release is None:
            raise PackageNotFoundError(f"{full_name}@{version_id}", source=SourceType.GITHUB)
        return release

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        not_found_id: str | None = None,
    ) -> Any:
        try:
            response = await self._client.request(method, path, params=params)
        except httpx.HTTPError as exc:
            raise SourceError(
                f"GitHub network error for {method} {path}: {exc}",
                source=SourceType.GITHUB,
            ) from exc

        if response.status_code == 404:
            raise PackageNotFoundError(not_found_id or path, source=SourceType.GITHUB)
        if response.status_code in (403, 429) and (
            response.status_code == 429
            or response.headers.get("X-RateLimit-Remaining") == "0"
        ):
            retry_raw = response.headers.get("Retry-After")
            retry_after: float | None = None
            if retry_raw:
                try:
                    retry_after = float(retry_raw)
                except ValueError:
                    retry_after = None
            raise RateLimitError(
                "GitHub API rate limit exceeded (set GITHUB_TOKEN for higher limits)",
                source=SourceType.GITHUB,
                retry_after_seconds=retry_after,
            )
        if response.status_code >= 400:
            raise SourceError(
                f"GitHub API error {response.status_code} for {method} {path}: {response.text}",
                source=SourceType.GITHUB,
                status_code=response.status_code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise SourceError(
                f"Invalid JSON payload returned by GitHub for {method} {path}",
                source=SourceType.GITHUB,
                status_code=response.status_code,
            ) from exc


def _split_repo(identifier: str) -> tuple[str, str]:
    cleaned = identifier.strip()
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = cleaned.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]

    parts = cleaned.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise PackageNotFoundError(identifier, source=SourceType.GITHUB)
    return parts[0], parts[1]


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_repo(data: dict[str, Any]) -> PackageProject:
    full_name = str(data["full_name"])
    repo_name = str(data.get("name") or full_name.split("/")[-1])
    owner_obj = data.get("owner") or {}
    owner_login = owner_obj.get("login")
    html_url = data.get("html_url") or f"https://github.com/{full_name}"
    return PackageProject(
        ref=ProviderRef(
            source=SourceType.GITHUB,
            project_id=full_name,
            slug=repo_name.lower(),
        ),
        slug=repo_name.lower(),
        name=repo_name,
        summary=str(data.get("description") or ""),
        authors=[str(owner_login)] if owner_login else [],
        categories=[str(t) for t in data.get("topics") or []],
        project_url=html_url,
        source_url=html_url,
        downloads=(
            int(data["stargazers_count"])
            if data.get("stargazers_count") is not None
            else None
        ),
        updated_at=_parse_datetime(data.get("pushed_at") or data.get("updated_at")),
    )


def _detect_loaders(*texts: str) -> list[ModLoader]:
    found: list[ModLoader] = []
    combined = " ".join(texts)
    for loader, pattern in _LOADER_PATTERNS:
        if pattern.search(combined):
            found.append(loader)
    return found


def _detect_game_versions(*texts: str) -> list[str]:
    versions: list[str] = []
    for text in texts:
        for match in _MC_VERSION_RE.findall(text):
            if match not in versions:
                versions.append(match)
    return versions


def _parse_asset_hashes(asset: dict[str, Any]) -> FileHashes:
    digest = asset.get("digest")
    if isinstance(digest, str) and digest.lower().startswith("sha256:"):
        return FileHashes(sha256=digest.split(":", 1)[1].strip())
    return FileHashes()


def _select_jar_assets(
    raw_assets: list[dict[str, Any]],
    *,
    requested_loader: ModLoader | None,
    requested_game_version: str | None,
) -> list[dict[str, Any]]:
    all_jars = [
        asset
        for asset in raw_assets
        if str(asset.get("name", "")).lower().endswith(".jar")
        and asset.get("browser_download_url")
    ]
    if not all_jars:
        return []

    non_dev = [
        asset
        for asset in all_jars
        if not str(asset["name"]).lower().endswith(_EXCLUDED_JAR_SUFFIXES)
    ]
    candidates = non_dev or all_jars

    if requested_loader is not None:
        matching_loader: list[dict[str, Any]] = []
        loader_agnostic: list[dict[str, Any]] = []
        for asset in candidates:
            asset_loaders = _detect_loaders(str(asset["name"]))
            if requested_loader in asset_loaders:
                matching_loader.append(asset)
            elif not asset_loaders:
                loader_agnostic.append(asset)
        candidates = matching_loader or loader_agnostic

    if requested_game_version is not None and len(candidates) > 1:
        matching_mc = [
            asset
            for asset in candidates
            if requested_game_version in _detect_game_versions(str(asset["name"]))
        ]
        if matching_mc:
            candidates = matching_mc

    return candidates


def _parse_release(
    full_name: str,
    data: dict[str, Any],
    *,
    requested_game_version: str | None = None,
    requested_loader: ModLoader | None = None,
) -> PackageRelease | None:
    selected_assets = _select_jar_assets(
        data.get("assets") or [],
        requested_loader=requested_loader,
        requested_game_version=requested_game_version,
    )
    if not selected_assets:
        return None

    tag_name = str(data.get("tag_name") or data["id"])
    release_name = str(data.get("name") or tag_name)
    version_id = str(data.get("id") or tag_name)

    primary_asset = selected_assets[0]
    primary_filename = str(primary_asset["name"])

    lower_meta = f"{tag_name} {release_name}".lower()
    if "alpha" in lower_meta:
        channel = ReleaseChannel.ALPHA
    elif data.get("prerelease") or "beta" in lower_meta or "-rc" in lower_meta:
        channel = ReleaseChannel.BETA
    else:
        channel = ReleaseChannel.RELEASE

    loaders = _detect_loaders(primary_filename) or _detect_loaders(tag_name, release_name)
    if not loaders and requested_loader is not None:
        loaders = [requested_loader]

    game_versions = _detect_game_versions(primary_filename, tag_name, release_name)
    if not game_versions and requested_game_version is not None:
        game_versions = [requested_game_version]

    files = [
        PackageFile(
            filename=str(asset["name"]),
            url=str(asset["browser_download_url"]),
            size=int(asset.get("size", 0)),
            hashes=_parse_asset_hashes(asset),
            primary=(idx == 0),
        )
        for idx, asset in enumerate(selected_assets)
    ]

    version_number = tag_name.lstrip("vV") or tag_name
    return PackageRelease(
        ref=ProviderRef(
            source=SourceType.GITHUB,
            project_id=full_name,
            version_id=version_id,
        ),
        version_number=version_number,
        name=release_name,
        channel=channel,
        game_versions=game_versions,
        loaders=loaders,
        files=files,
        published_at=_parse_datetime(data.get("published_at") or data.get("created_at")),
        changelog=data.get("body"),
    )
