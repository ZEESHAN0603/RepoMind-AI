import asyncio
import hashlib
import random
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import weakref

import httpx

from app.core.config import settings
from app.core.exceptions import (
    AppException,
    BadRequestException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
)
from app.core.logging import logger


class GitHubService:
    """Handles communication with the GitHub REST API, rate limits, caching, and repository retrieval."""

    GITHUB_API_BASE = "https://api.github.com"
    GITHUB_API_VERSION = "2022-11-28"
    MAX_CACHE_ENTRIES = 512
    MAX_CONCURRENT_REQUESTS = 4
    MAX_TRANSIENT_RETRIES = 2

    URL_REGEX = re.compile(
        r"^(?:https?://)?(?:www\.)?github\.com/(?P<owner>[a-zA-Z0-9_\-\.]+)/(?P<repo>[a-zA-Z0-9_\-\.]+?)(?:\.git)?/?$"
    )
    SSH_REGEX = re.compile(
        r"^git@github\.com:(?P<owner>[a-zA-Z0-9_\-\.]+)/(?P<repo>[a-zA-Z0-9_\-\.]+?)(?:\.git)?$"
    )

    _response_cache: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
    _cache_lock = threading.Lock()
    _loop_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
    _inflight_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Task]]" = weakref.WeakKeyDictionary()

    @classmethod
    def clear_cache(cls) -> None:
        """Clears cached GitHub API responses (useful in tests or after force-refresh)."""
        with cls._cache_lock:
            cls._response_cache.clear()

    @classmethod
    def _get_semaphore(cls) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = cls._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(cls.MAX_CONCURRENT_REQUESTS)
            cls._loop_semaphores[loop] = sem
        return sem

    @classmethod
    def _get_inflight_map(cls) -> Dict[str, asyncio.Task]:
        loop = asyncio.get_running_loop()
        inflight = cls._inflight_by_loop.get(loop)
        if inflight is None:
            inflight = {}
            cls._inflight_by_loop[loop] = inflight
        return inflight

    @classmethod
    def _make_cache_key(
        cls,
        url: str,
        params: Optional[Dict[str, Any]],
        access_token: Optional[str],
        accept: str,
    ) -> str:
        token_fp = hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:12] if access_token else "anon"
        param_str = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        return f"{url}?{param_str}|accept={accept}|auth={token_fp}"

    @classmethod
    def _cache_get(cls, key: str) -> Tuple[bool, Any]:
        now = time.monotonic()
        with cls._cache_lock:
            entry = cls._response_cache.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                cls._response_cache.pop(key, None)
                return False, None
            cls._response_cache.move_to_end(key)
            return True, value

    @classmethod
    def _cache_set(cls, key: str, value: Any, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + ttl_seconds
        with cls._cache_lock:
            cls._response_cache[key] = (expires_at, value)
            cls._response_cache.move_to_end(key)
            while len(cls._response_cache) > cls.MAX_CACHE_ENTRIES:
                cls._response_cache.popitem(last=False)

    @classmethod
    def parse_github_url(cls, url: str) -> Tuple[str, str]:
        """
        Parses and validates a GitHub URL.
        Returns: (owner, repository_name)
        Raises: BadRequestException if format is invalid.
        """
        if not url:
            raise BadRequestException("Repository URL cannot be empty")

        url_clean = url.strip()
        match = cls.URL_REGEX.match(url_clean) or cls.SSH_REGEX.match(url_clean)
        if not match:
            raise BadRequestException(
                "Invalid GitHub repository URL. Expected format: https://github.com/owner/repository"
            )

        owner = match.group("owner")
        repo = match.group("repo")
        if repo.endswith(".git"):
            repo = repo[:-4]

        return owner, repo

    @classmethod
    def _get_headers(
        cls,
        access_token: Optional[str] = None,
        accept: str = "application/vnd.github+json",
    ) -> Dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": cls.GITHUB_API_VERSION,
            "User-Agent": "RepoMind-Ingestion-Platform",
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    @classmethod
    def _parse_rate_limit_headers(cls, headers: httpx.Headers) -> Dict[str, Any]:
        limit_raw = headers.get("x-ratelimit-limit")
        remaining_raw = headers.get("x-ratelimit-remaining")
        reset_raw = headers.get("x-ratelimit-reset")
        retry_after_raw = headers.get("retry-after")

        limit_val = int(limit_raw) if limit_raw and limit_raw.isdigit() else None
        remaining_val = int(remaining_raw) if remaining_raw and remaining_raw.isdigit() else None

        reset_at: Optional[str] = None
        retry_after_seconds: Optional[int] = None

        if retry_after_raw and retry_after_raw.strip().isdigit():
            retry_after_seconds = max(1, int(retry_after_raw.strip()))
            reset_at = (datetime.now(timezone.utc) + timedelta(seconds=retry_after_seconds)).isoformat()

        if reset_raw and reset_raw.strip().isdigit():
            reset_epoch = int(reset_raw.strip())
            reset_dt = datetime.fromtimestamp(reset_epoch, tz=timezone.utc)
            reset_at = reset_dt.isoformat()
            if retry_after_seconds is None:
                diff = int((reset_dt - datetime.now(timezone.utc)).total_seconds())
                retry_after_seconds = max(1, diff)

        return {
            "limit": limit_val,
            "remaining": remaining_val,
            "reset_at": reset_at,
            "retry_after_seconds": retry_after_seconds,
        }

    @classmethod
    def _format_wait_hint(cls, rl_info: Dict[str, Any]) -> str:
        seconds = rl_info.get("retry_after_seconds")
        reset_at = rl_info.get("reset_at")
        if seconds is not None:
            if seconds < 60:
                wait_str = f"in ~{seconds}s"
            else:
                mins = max(1, round(seconds / 60))
                wait_str = f"in ~{mins} min"
            if reset_at:
                try:
                    dt = datetime.fromisoformat(reset_at)
                    return f"Try again {wait_str} (resets at {dt.strftime('%H:%M:%S UTC')})."
                except Exception:
                    return f"Try again {wait_str}."
            return f"Try again {wait_str}."
        return "Please wait shortly before retrying."

    @classmethod
    def _raise_for_github_error(
        cls,
        res: httpx.Response,
        context: str,
        access_token: Optional[str],
        not_found_message: Optional[str] = None,
    ) -> None:
        status_code = res.status_code
        rl_info = cls._parse_rate_limit_headers(res.headers)
        rl_info["authenticated"] = bool(access_token)

        body_text = ""
        api_message = ""
        try:
            body_text = res.text or ""
            if "application/json" in (res.headers.get("content-type") or "").lower():
                api_message = str(res.json().get("message") or "")
        except Exception:
            pass

        lower_msg = f"{api_message} {body_text}".lower()

        if status_code == 401:
            raise UnauthorizedException(
                "GitHub authorization expired or was revoked. Please reconnect GitHub in Settings.",
                details=rl_info,
            )

        if status_code == 404:
            if not_found_message:
                raise NotFoundException(not_found_message, details=rl_info)
            raise NotFoundException(f"GitHub resource not found while {context}.", details=rl_info)

        if status_code in (403, 429):
            is_secondary = (
                "secondary rate limit" in lower_msg
                or "abuse detection" in lower_msg
                or (status_code == 429 and rl_info.get("remaining") != 0 and rl_info.get("retry_after_seconds") is not None)
                or (res.headers.get("retry-after") is not None and rl_info.get("remaining") != 0)
            )
            if is_secondary:
                hint = cls._format_wait_hint(rl_info)
                raise AppException(
                    message=f"GitHub secondary rate limit triggered while {context}. {hint}",
                    status_code=429,
                    code="GITHUB_SECONDARY_RATE_LIMITED",
                    details=rl_info,
                )

            is_primary = (
                rl_info.get("remaining") == 0
                or "rate limit" in lower_msg
                or status_code == 429
            )
            if is_primary:
                hint = cls._format_wait_hint(rl_info)
                if access_token:
                    msg = f"GitHub API rate limit exceeded for your GitHub App installation while {context}. {hint}"
                else:
                    msg = f"Unauthenticated GitHub API rate limit exceeded while {context}. Connect GitHub in Settings or {hint[0].lower() + hint[1:]}"
                raise AppException(
                    message=msg,
                    status_code=429,
                    code="GITHUB_RATE_LIMITED",
                    details=rl_info,
                )

            raise ForbiddenException(
                api_message
                or f"Permission denied by GitHub while {context}. Verify repository access in GitHub App settings.",
                details=rl_info,
            )

        raise BadRequestException(
            f"GitHub API error (HTTP {status_code}) while {context}: {api_message or 'unexpected response'}"
        )

    @classmethod
    async def _request_with_retry(
        cls,
        url: str,
        *,
        context: str,
        access_token: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        accept: str = "application/vnd.github+json",
        timeout: float = 20.0,
        cache_ttl_seconds: float = 0.0,
        not_found_message: Optional[str] = None,
        return_raw_bytes: bool = False,
    ) -> Any:
        """
        Executes a rate-limit-aware, deduplicated, bounded-concurrency GET request to GitHub.
        - Never retries 401/403/404/429 rate-limit responses.
        - Retries transient 5xx/network failures with exponential backoff + jitter.
        """
        cache_key = cls._make_cache_key(url, params, access_token, accept)
        if cache_ttl_seconds > 0:
            hit, cached_val = cls._cache_get(cache_key)
            if hit:
                return cached_val

        inflight = cls._get_inflight_map()
        existing_task = inflight.get(cache_key)
        if existing_task is not None and not existing_task.done():
            return await asyncio.shield(existing_task)

        async def _execute() -> Any:
            headers = cls._get_headers(access_token, accept=accept)
            sem = cls._get_semaphore()
            last_exc: Optional[Exception] = None

            for attempt in range(cls.MAX_TRANSIENT_RETRIES + 1):
                try:
                    async with sem:
                        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                            res = await client.get(url, headers=headers, params=params)
                except httpx.RequestError as exc:
                    last_exc = exc
                    if attempt < cls.MAX_TRANSIENT_RETRIES:
                        delay = 0.35 * (2 ** attempt) + random.uniform(0.0, 0.25)
                        await asyncio.sleep(delay)
                        continue
                    logger.error("GitHub API network failure while %s: %s", context, exc)
                    raise BadRequestException(f"Network error while connecting to GitHub: {exc}")

                if res.status_code == 200:
                    data = res.content if return_raw_bytes else res.json()
                    if cache_ttl_seconds > 0:
                        cls._cache_set(cache_key, data, cache_ttl_seconds)
                    return data

                if res.status_code in (500, 502, 503, 504) and attempt < cls.MAX_TRANSIENT_RETRIES:
                    delay = 0.35 * (2 ** attempt) + random.uniform(0.0, 0.25)
                    await asyncio.sleep(delay)
                    continue

                cls._raise_for_github_error(
                    res,
                    context=context,
                    access_token=access_token,
                    not_found_message=not_found_message,
                )

            raise BadRequestException(f"GitHub request failed while {context}: {last_exc}")

        task = asyncio.create_task(_execute())
        inflight[cache_key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if inflight.get(cache_key) is task:
                inflight.pop(cache_key, None)

    @classmethod
    async def get_repository_metadata(
        cls,
        owner: str,
        repo: str,
        access_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetches repository metadata from the GitHub REST API."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}"
        not_found_msg = (
            f"GitHub repository '{owner}/{repo}' was not found. If this is a private repository, please connect your GitHub account."
            if not access_token
            else f"GitHub repository '{owner}/{repo}' not found or you lack permission."
        )
        data = await cls._request_with_retry(
            url,
            context=f"fetching metadata for {owner}/{repo}",
            access_token=access_token,
            timeout=15.0,
            cache_ttl_seconds=60.0,
            not_found_message=not_found_msg,
        )
        return {
            "name": data.get("name", repo),
            "owner": data.get("owner", {}).get("login", owner),
            "full_name": data.get("full_name", f"{owner}/{repo}"),
            "default_branch": data.get("default_branch", "main"),
            "visibility": "private" if data.get("private") else "public",
            "is_private": data.get("private", False),
            "is_archived": data.get("archived", False),
            "description": data.get("description"),
            "primary_language": data.get("language"),
            "size_kb": data.get("size", 0),
            "html_url": data.get("html_url", f"https://github.com/{owner}/{repo}"),
        }

    @classmethod
    async def get_repository_languages(
        cls,
        owner: str,
        repo: str,
        access_token: Optional[str] = None,
    ) -> Dict[str, int]:
        """Fetches repository language byte counts from GitHub's /languages endpoint."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/languages"
        try:
            data = await cls._request_with_retry(
                url,
                context=f"fetching languages for {owner}/{repo}",
                access_token=access_token,
                timeout=15.0,
                cache_ttl_seconds=120.0,
            )
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float)) and v > 0}
        except (UnauthorizedException, AppException):
            raise
        except Exception as exc:
            logger.warning("GitHub languages API lookup failed for %s/%s: %s", owner, repo, exc)
        return {}

    @classmethod
    async def get_repository_branches(
        cls,
        owner: str,
        repo: str,
        access_token: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieves list of branches for a repository."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/branches"
        try:
            data = await cls._request_with_retry(
                url,
                context=f"fetching branches for {owner}/{repo}",
                access_token=access_token,
                params={"per_page": 100},
                timeout=15.0,
                cache_ttl_seconds=60.0,
            )
        except UnauthorizedException:
            raise
        except Exception as exc:
            logger.warning("GitHub branches fetch failed for %s/%s: %s", owner, repo, exc)
            return []

        return [
            {
                "name": b.get("name"),
                "commit_sha": b.get("commit", {}).get("sha"),
            }
            for b in (data or [])
        ]

    @classmethod
    async def get_latest_commit_sha(
        cls,
        owner: str,
        repo: str,
        branch: str,
        access_token: Optional[str] = None,
    ) -> Optional[str]:
        """Retrieves latest commit SHA for a specific branch."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{branch}"
        try:
            data = await cls._request_with_retry(
                url,
                context=f"resolving latest commit for {owner}/{repo}@{branch}",
                access_token=access_token,
                timeout=15.0,
                cache_ttl_seconds=30.0,
            )
            return data.get("sha") if isinstance(data, dict) else None
        except (UnauthorizedException, ForbiddenException, NotFoundException, AppException):
            raise
        except Exception as e:
            logger.warning("Failed to fetch commit SHA: %s", e)
            return None

    @classmethod
    async def download_archive(
        cls,
        owner: str,
        repo: str,
        branch: str,
        destination_zip_path: Path,
        access_token: Optional[str] = None,
    ) -> Path:
        """
        Streams repository zipball archive to a file.
        Enforces maximum download size limit to avoid infinite stream attacks.
        """
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/zipball/{branch}"
        headers = cls._get_headers(access_token, accept="application/vnd.github+json")
        max_bytes = settings.MAX_UPLOAD_SIZE_BYTES
        downloaded = 0

        try:
            async with cls._get_semaphore():
                async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                    async with client.stream("GET", url, headers=headers) as response:
                        if response.status_code != 200:
                            await response.aread()
                            cls._raise_for_github_error(
                                response,
                                context=f"downloading archive for {owner}/{repo}@{branch}",
                                access_token=access_token,
                                not_found_message=f"Branch '{branch}' or repository '{owner}/{repo}' not found.",
                            )

                        destination_zip_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(destination_zip_path, "wb") as f:
                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                downloaded += len(chunk)
                                if downloaded > max_bytes:
                                    raise BadRequestException(
                                        f"Repository archive exceeds maximum download limit of {max_bytes // (1024 * 1024)} MB"
                                    )
                                f.write(chunk)
            return destination_zip_path
        except Exception as e:
            if destination_zip_path.exists():
                destination_zip_path.unlink(missing_ok=True)
            if isinstance(e, AppException):
                raise
            raise BadRequestException(f"Failed to download GitHub repository archive: {e}")

    # GitHub OAuth support (legacy fallback)
    @classmethod
    def get_oauth_authorization_url(cls, state: str) -> str:
        """Constructs GitHub OAuth2 authorization URL with minimum required scopes."""
        client_id = settings.GITHUB_CLIENT_ID
        if not client_id:
            client_id = "repomind-dev-client"
        return (
            f"https://github.com/login/oauth/authorize"
            f"?client_id={client_id}"
            f"&scope=repo,read:user"
            f"&state={state}"
        )

    @classmethod
    async def exchange_oauth_code(cls, code: str) -> Dict[str, Any]:
        """Exchanges authorization code for GitHub access token."""
        url = "https://github.com/login/oauth/access_token"
        payload = {
            "client_id": settings.GITHUB_CLIENT_ID,
            "client_secret": settings.GITHUB_CLIENT_SECRET,
            "code": code,
        }
        headers = {"Accept": "application/json"}

        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.post(url, json=payload, headers=headers)
            if res.status_code != 200:
                raise BadRequestException("Failed to exchange OAuth code with GitHub")
            data = res.json()
            if "error" in data:
                raise BadRequestException(f"GitHub OAuth error: {data.get('error_description') or data['error']}")
            return data

    @classmethod
    async def get_authenticated_user(cls, access_token: str) -> Dict[str, Any]:
        """Fetches profile of the authenticated GitHub user."""
        url = f"{cls.GITHUB_API_BASE}/user"
        return await cls._request_with_retry(
            url,
            context="fetching authenticated GitHub user",
            access_token=access_token,
            timeout=15.0,
        )

    @classmethod
    async def list_recent_commits(
        cls,
        owner: str,
        repo: str,
        branch: Optional[str] = None,
        limit: int = 20,
        access_token: Optional[str] = None,
        page: int = 1,
    ) -> List[Dict[str, Any]]:
        """Lists recent commits for a repository/branch via GitHub REST API with pagination."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/commits"
        params: Dict[str, Any] = {
            "per_page": min(max(1, limit), 100),
            "page": max(1, page),
        }
        if branch:
            params["sha"] = branch

        commits_data = await cls._request_with_retry(
            url,
            context=f"listing commits for {owner}/{repo}",
            access_token=access_token,
            params=params,
            timeout=15.0,
            cache_ttl_seconds=30.0,
            not_found_message=f"Repository {owner}/{repo} or branch not found on GitHub",
        )
        results: List[Dict[str, Any]] = []
        seen_shas = set()
        for c in (commits_data or []):
            sha = c.get("sha")
            if not sha or sha in seen_shas:
                continue
            seen_shas.add(sha)
            commit_obj = c.get("commit", {})
            author_obj = commit_obj.get("author", {})
            results.append({
                "sha": sha,
                "short_sha": sha[:7],
                "message": commit_obj.get("message", "").strip(),
                "author_name": author_obj.get("name"),
                "author_email": author_obj.get("email"),
                "author_date": author_obj.get("date"),
                "html_url": c.get("html_url"),
            })
        return results

    @classmethod
    async def get_commit_details(
        cls,
        owner: str,
        repo: str,
        commit_sha: str,
        access_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retrieves detailed information and changed files for a specific commit."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/commits/{commit_sha}"
        data = await cls._request_with_retry(
            url,
            context=f"fetching commit {commit_sha[:7]} in {owner}/{repo}",
            access_token=access_token,
            timeout=20.0,
            cache_ttl_seconds=600.0 if len(commit_sha) >= 20 else 30.0,
            not_found_message=f"Commit {commit_sha} not found in {owner}/{repo}",
        )
        if not isinstance(data, dict):
            return {}
        commit_obj = data.get("commit", {})
        author_obj = commit_obj.get("author", {})
        stats = data.get("stats", {})
        files = []
        for f in data.get("files", []):
            files.append({
                "filename": f.get("filename"),
                "previous_filename": f.get("previous_filename"),
                "status": f.get("status"),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "changes": f.get("changes", 0),
                "patch": f.get("patch"),
            })
        return {
            "sha": data.get("sha"),
            "short_sha": data.get("sha", "")[:7],
            "parents": [p.get("sha") for p in data.get("parents", []) if p.get("sha")],
            "message": commit_obj.get("message", "").strip(),
            "author_name": author_obj.get("name"),
            "author_email": author_obj.get("email"),
            "commit_timestamp": author_obj.get("date"),
            "html_url": data.get("html_url"),
            "total_additions": stats.get("additions", 0),
            "total_deletions": stats.get("deletions", 0),
            "total_files": len(files),
            "files": files,
        }

    @classmethod
    async def compare_commits(
        cls,
        owner: str,
        repo: str,
        base_sha: str,
        target_sha: str,
        access_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compares two commits or branches using GitHub Compare API."""
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{base_sha}...{target_sha}"
        data = await cls._request_with_retry(
            url,
            context=f"comparing {base_sha[:7]}...{target_sha[:7]} in {owner}/{repo}",
            access_token=access_token,
            timeout=30.0,
            cache_ttl_seconds=300.0,
            not_found_message=f"Comparison {base_sha}...{target_sha} not found in {owner}/{repo}",
        )
        if not isinstance(data, dict):
            return {"status": "unknown", "ahead_by": 0, "behind_by": 0, "total_commits": 0, "files": []}
        files = []
        for f in data.get("files", []):
            files.append({
                "filename": f.get("filename"),
                "previous_filename": f.get("previous_filename"),
                "status": f.get("status"),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "changes": f.get("changes", 0),
                "patch": f.get("patch"),
            })
        return {
            "status": data.get("status"),
            "ahead_by": data.get("ahead_by", 0),
            "behind_by": data.get("behind_by", 0),
            "total_commits": data.get("total_commits", 0),
            "files": files,
        }

    @classmethod
    async def get_raw_file_content(
        cls,
        owner: str,
        repo: str,
        file_path: str,
        ref: Optional[str] = None,
        access_token: Optional[str] = None,
        max_bytes: int = 512 * 1024,
    ) -> Optional[bytes]:
        """Fetches raw file bytes for a single repository file from the GitHub Contents API."""
        clean_path = file_path.replace("\\", "/").lstrip("/")
        if not clean_path:
            return None
        url = f"{cls.GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{clean_path}"
        params: Dict[str, str] = {}
        if ref:
            params["ref"] = ref

        try:
            raw = await cls._request_with_retry(
                url,
                context=f"fetching file {clean_path} from {owner}/{repo}",
                access_token=access_token,
                params=params,
                accept="application/vnd.github.raw+json",
                timeout=15.0,
                cache_ttl_seconds=300.0 if (ref and len(ref) >= 20) else 30.0,
                return_raw_bytes=True,
            )
            return raw[: max_bytes + 1] if isinstance(raw, (bytes, bytearray)) else None
        except UnauthorizedException:
            raise
        except Exception as e:
            logger.warning("Failed to fetch raw file %s from GitHub: %s", clean_path, e)
            return None
