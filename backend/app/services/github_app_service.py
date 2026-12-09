import asyncio
import base64
import hashlib
import hmac
import json
import random
import re
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar

import httpx
import jwt
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.exceptions import (
    AppException,
    BadRequestException,
    ForbiddenException,
    UnauthorizedException,
)
from app.core.logging import logger
from app.models.github_connection import GitHubConnection
from app.models.operational_state import GitHubOAuthNonce, GitHubWebhookDelivery
from app.repositories.github_connection_repository import GitHubConnectionRepository


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_github_timestamp(value: Optional[str]) -> datetime:
    if not value:
        return datetime.now(timezone.utc) + timedelta(minutes=55)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc) + timedelta(minutes=55)


class GitHubAppService:
    """
    Manages GitHub App authentication, RS256 JWT generation, short-lived
    installation access token issuance/refresh, repository synchronization,
    state validation, and webhook signature verification.
    """

    GITHUB_API_BASE = "https://api.github.com"
    GITHUB_API_VERSION = "2022-11-28"
    TOKEN_REFRESH_BUFFER_SECONDS = 120
    WEBHOOK_DELIVERY_TTL_SECONDS = 86400
    MAX_DELIVERY_CACHE_SIZE = 2048
    STATE_NONCE_TTL_SECONDS = 900
    MAX_STATE_NONCE_CACHE_SIZE = 4096
    MAX_TRANSIENT_RETRIES = 2

    _token_cache: Dict[str, Tuple[str, datetime]] = {}
    _token_cache_lock = threading.Lock()
    _delivery_cache: "OrderedDict[str, float]" = OrderedDict()
    _delivery_cache_lock = threading.Lock()
    _used_state_nonces: "OrderedDict[str, float]" = OrderedDict()
    _state_nonce_lock = threading.Lock()

    @classmethod
    def clear_token_cache(cls, installation_id: Optional[str] = None) -> None:
        with cls._token_cache_lock:
            if installation_id:
                cls._token_cache.pop(str(installation_id), None)
            else:
                cls._token_cache.clear()

    @classmethod
    def is_duplicate_webhook_delivery(cls, delivery_id: Optional[str]) -> bool:
        """Records X-GitHub-Delivery and returns True if already processed within TTL."""
        if not delivery_id or not delivery_id.strip():
            return False
        key = delivery_id.strip()
        now = time.time()
        with cls._delivery_cache_lock:
            # Prune expired entries
            expired = [k for k, ts in cls._delivery_cache.items() if now - ts > cls.WEBHOOK_DELIVERY_TTL_SECONDS]
            for k in expired:
                cls._delivery_cache.pop(k, None)
            if key in cls._delivery_cache:
                return True
            cls._delivery_cache[key] = now
            while len(cls._delivery_cache) > cls.MAX_DELIVERY_CACHE_SIZE:
                cls._delivery_cache.popitem(last=False)
            return False

    @classmethod
    async def record_webhook_delivery(
        cls,
        session: AsyncSession,
        delivery_id: Optional[str],
        event_type: Optional[str] = None,
    ) -> bool:
        """
        Shared PostgreSQL-backed webhook delivery deduplication.
        Atomically inserts X-GitHub-Delivery; returns True if duplicate delivery.
        """
        if not delivery_id or not delivery_id.strip():
            return False
        key = delivery_id.strip()
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=cls.WEBHOOK_DELIVERY_TTL_SECONDS)

        try:
            async with session.begin_nested():
                session.add(
                    GitHubWebhookDelivery(
                        delivery_id=key,
                        event_type=(event_type or "")[:64] or None,
                        expires_at=expires_at,
                        received_at=now,
                    )
                )
                await session.flush()
            return False
        except IntegrityError:
            return True

    @classmethod
    async def is_state_nonce_used_db(cls, session: AsyncSession, nonce: str) -> bool:
        if not nonce or not nonce.strip():
            return False
        existing = await session.get(GitHubOAuthNonce, nonce.strip())
        if existing is None:
            return False
        exp = _ensure_utc(existing.expires_at)
        return exp is not None and exp >= datetime.now(timezone.utc)

    @classmethod
    async def consume_state_nonce_db(
        cls,
        session: AsyncSession,
        payload: Dict[str, Any],
    ) -> None:
        """
        Atomically consumes an OAuth state nonce in shared PostgreSQL storage.
        Raises ForbiddenException if another instance already consumed this nonce.
        """
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            raise BadRequestException("Invalid GitHub state nonce.")
        key = nonce.strip()
        now = datetime.now(timezone.utc)
        exp_ts = float(payload.get("exp") or (time.time() + cls.STATE_NONCE_TTL_SECONDS))
        expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
        user_id = payload.get("sub")

        try:
            async with session.begin_nested():
                session.add(
                    GitHubOAuthNonce(
                        nonce=key,
                        user_id=str(user_id)[:36] if user_id else None,
                        expires_at=expires_at,
                        consumed_at=now,
                    )
                )
                await session.flush()
        except IntegrityError:
            raise ForbiddenException("GitHub state token has already been used.")

        cls.consume_state_nonce(payload)

    @classmethod
    async def cleanup_expired_shared_state(cls, session: AsyncSession) -> Dict[str, int]:
        """Deletes expired OAuth nonces and webhook delivery records from shared storage."""
        now = datetime.now(timezone.utc)
        nonce_res = await session.execute(
            delete(GitHubOAuthNonce).where(GitHubOAuthNonce.expires_at < now)
        )
        delivery_res = await session.execute(
            delete(GitHubWebhookDelivery).where(GitHubWebhookDelivery.expires_at < now)
        )
        await session.flush()
        return {
            "deleted_nonces": int(nonce_res.rowcount or 0),
            "deleted_deliveries": int(delivery_res.rowcount or 0),
        }

    @classmethod
    def _has_private_key_material(cls) -> bool:
        return bool(
            settings.GITHUB_PRIVATE_KEY.strip()
            or getattr(settings, "GITHUB_PRIVATE_KEY_BASE64", "").strip()
            or getattr(settings, "GITHUB_PRIVATE_KEY_PATH", "").strip()
        )

    @classmethod
    def is_configured(cls) -> bool:
        return bool(
            settings.GITHUB_APP_ID.strip()
            and cls._has_private_key_material()
            and settings.GITHUB_APP_SLUG.strip()
        )

    @classmethod
    def get_configuration_issue(cls) -> Optional[str]:
        """Returns a human-readable configuration error if GitHub App credentials are incomplete or malformed."""
        if not settings.GITHUB_APP_ID.strip():
            return "GITHUB_APP_ID is not configured on this server."
        if not settings.GITHUB_APP_SLUG.strip():
            return "GITHUB_APP_SLUG is not configured on this server."
        if not cls._has_private_key_material():
            return "GITHUB_PRIVATE_KEY is not configured on this server."
        try:
            cls._normalize_private_key()
        except BadRequestException as exc:
            return exc.message
        return None

    @classmethod
    def _normalize_private_key(cls) -> str:
        raw = ""
        key_path = getattr(settings, "GITHUB_PRIVATE_KEY_PATH", "").strip()
        if key_path:
            p = Path(key_path)
            if not p.is_file():
                raise BadRequestException("Configured GITHUB_PRIVATE_KEY_PATH file does not exist.")
            raw = p.read_text(encoding="utf-8")

        if not raw:
            b64 = getattr(settings, "GITHUB_PRIVATE_KEY_BASE64", "").strip()
            if b64:
                try:
                    raw = base64.b64decode(b64).decode("utf-8")
                except Exception:
                    raise BadRequestException("Configured GITHUB_PRIVATE_KEY_BASE64 is not valid base64 PEM data.")

        if not raw:
            raw = settings.GITHUB_PRIVATE_KEY.strip()

        if not raw:
            raise BadRequestException("GitHub App private key is not configured on this server.")
        if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
            raw = raw[1:-1]
        normalized = raw.replace("\\r\\n", "\n").replace("\\n", "\n").strip()
        if "-----BEGIN" not in normalized:
            raise BadRequestException("Configured GITHUB_PRIVATE_KEY is not a valid PEM private key.")
        if "-----END" not in normalized:
            raise BadRequestException(
                "Configured GITHUB_PRIVATE_KEY appears truncated (missing -----END). "
                "Store multi-line PEM keys on a single line using \\n escapes or GITHUB_PRIVATE_KEY_BASE64."
            )
        return normalized

    @classmethod
    def _app_headers(cls, app_jwt: str) -> Dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {app_jwt}",
            "X-GitHub-Api-Version": cls.GITHUB_API_VERSION,
            "User-Agent": "RepoMind-GitHub-App",
        }

    @classmethod
    def _token_headers(cls, token: str) -> Dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": cls.GITHUB_API_VERSION,
            "User-Agent": "RepoMind-GitHub-App",
        }

    @classmethod
    def generate_app_jwt(cls) -> str:
        """Generates a short-lived RS256 JWT signed with the GitHub App private key."""
        app_id = settings.GITHUB_APP_ID.strip()
        if not app_id:
            raise BadRequestException("GITHUB_APP_ID is not configured on this server.")

        private_key = cls._normalize_private_key()
        now = int(time.time())
        payload = {
            "iat": now - 60,  # 60s clock drift allowance
            "exp": now + 540,  # 9 minutes (GitHub max is 10 minutes)
            "iss": str(app_id),
        }
        try:
            encoded = jwt.encode(payload, private_key, algorithm="RS256")
            return encoded if isinstance(encoded, str) else encoded.decode("utf-8")
        except Exception as exc:
            logger.error("Failed to sign GitHub App JWT: %s", exc)
            raise BadRequestException("Failed to sign GitHub App authentication token. Check server key configuration.")

    @classmethod
    def clear_state_nonce_cache(cls) -> None:
        with cls._state_nonce_lock:
            cls._used_state_nonces.clear()

    @classmethod
    def _is_state_nonce_used(cls, nonce: str) -> bool:
        now = time.time()
        with cls._state_nonce_lock:
            expired = [k for k, ts in cls._used_state_nonces.items() if now > ts]
            for k in expired:
                cls._used_state_nonces.pop(k, None)
            return nonce in cls._used_state_nonces

    @classmethod
    def consume_state_nonce(cls, payload: Dict[str, Any]) -> None:
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            return
        exp_ts = float(payload.get("exp") or (time.time() + cls.STATE_NONCE_TTL_SECONDS))
        with cls._state_nonce_lock:
            cls._used_state_nonces[nonce] = exp_ts
            while len(cls._used_state_nonces) > cls.MAX_STATE_NONCE_CACHE_SIZE:
                cls._used_state_nonces.popitem(last=False)

    @classmethod
    def create_install_state(
        cls,
        user_id: str,
        installation_id: Optional[str] = None,
    ) -> str:
        """Creates a signed, short-lived state token bound to the current RepoMind user (and optional installation_id)."""
        now = datetime.now(timezone.utc)
        payload: Dict[str, Any] = {
            "sub": user_id,
            "purpose": "github_app_install",
            "nonce": secrets.token_urlsafe(16),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        }
        if installation_id is not None:
            payload["inst"] = str(installation_id)
        token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
        return token if isinstance(token, str) else token.decode("utf-8")

    @classmethod
    def _verify_signed_state(
        cls,
        state: str,
        current_user_id: str,
        *,
        expected_purpose: str,
        installation_id: Optional[str] = None,
        consume: bool = False,
    ) -> Dict[str, Any]:
        if not state:
            raise BadRequestException("Missing GitHub state parameter.")
        try:
            payload = jwt.decode(
                state,
                settings.JWT_SECRET,
                algorithms=[settings.JWT_ALGORITHM],
            )
        except jwt.ExpiredSignatureError:
            raise BadRequestException("GitHub authorization session expired. Please try connecting again.")
        except jwt.PyJWTError:
            raise BadRequestException("Invalid or forged GitHub state parameter.")

        if payload.get("purpose") != expected_purpose or payload.get("sub") != current_user_id:
            raise ForbiddenException("GitHub state does not match the authenticated RepoMind user.")

        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            raise BadRequestException("Invalid GitHub state nonce.")
        if cls._is_state_nonce_used(nonce):
            raise ForbiddenException("GitHub state token has already been used.")

        bound_inst = payload.get("inst")
        if bound_inst is not None:
            if installation_id is None or str(bound_inst) != str(installation_id):
                raise ForbiddenException("GitHub installation ID does not match signed state.")

        if consume:
            cls.consume_state_nonce(payload)
        return payload

    @classmethod
    def verify_install_state(
        cls,
        state: str,
        current_user_id: str,
        *,
        installation_id: Optional[str] = None,
        consume: bool = False,
    ) -> Dict[str, Any]:
        """Verifies the signed installation state, optional installation binding, and replay status."""
        return cls._verify_signed_state(
            state,
            current_user_id,
            expected_purpose="github_app_install",
            installation_id=installation_id,
            consume=consume,
        )

    @classmethod
    def create_oauth_state(cls, user_id: str) -> str:
        """Creates a signed, short-lived OAuth state token bound to the current RepoMind user."""
        now = datetime.now(timezone.utc)
        payload = {
            "sub": user_id,
            "purpose": "github_oauth",
            "nonce": secrets.token_urlsafe(16),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        }
        token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
        return token if isinstance(token, str) else token.decode("utf-8")

    @classmethod
    def verify_oauth_state(
        cls,
        state: str,
        current_user_id: str,
        *,
        consume: bool = True,
    ) -> Dict[str, Any]:
        """Verifies signed OAuth state, expiry, user binding, and single-use nonce."""
        return cls._verify_signed_state(
            state,
            current_user_id,
            expected_purpose="github_oauth",
            consume=consume,
        )

    @classmethod
    def get_installation_url(cls, state: str) -> str:
        slug = settings.GITHUB_APP_SLUG.strip()
        if not slug:
            raise BadRequestException("GITHUB_APP_SLUG is not configured on this server.")
        return f"https://github.com/apps/{slug}/installations/new?state={state}"

    @classmethod
    def get_manage_installation_url(
        cls,
        installation_id: Optional[str],
        account_type: Optional[str] = None,
        account_login: Optional[str] = None,
    ) -> Optional[str]:
        if not installation_id:
            return None
        if account_type == "Organization" and account_login:
            return f"https://github.com/organizations/{account_login}/settings/installations/{installation_id}"
        return f"https://github.com/settings/installations/{installation_id}"

    @classmethod
    def _sanitize_error_text(cls, text: str, *secret_values: Optional[str]) -> str:
        sanitized = text
        for secret in secret_values:
            if secret:
                sanitized = sanitized.replace(secret, "***")
        sanitized = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer ***", sanitized)
        return sanitized

    @classmethod
    def _parse_rate_limit_headers(cls, headers: httpx.Headers) -> Dict[str, Any]:
        limit_raw = headers.get("x-ratelimit-limit")
        remaining_raw = headers.get("x-ratelimit-remaining")
        reset_raw = headers.get("x-ratelimit-reset")
        retry_after_raw = headers.get("retry-after")

        retry_after_seconds: Optional[int] = None
        reset_at: Optional[str] = None

        if retry_after_raw and retry_after_raw.strip().isdigit():
            retry_after_seconds = max(1, int(retry_after_raw.strip()))
            reset_at = (datetime.now(timezone.utc) + timedelta(seconds=retry_after_seconds)).isoformat()

        if reset_raw and reset_raw.strip().isdigit():
            reset_ts = int(reset_raw.strip())
            reset_dt = datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            reset_at = reset_at or reset_dt.isoformat()
            if retry_after_seconds is None:
                diff = int((reset_dt - datetime.now(timezone.utc)).total_seconds())
                retry_after_seconds = max(1, diff)

        return {
            "limit": int(limit_raw) if limit_raw and limit_raw.isdigit() else None,
            "remaining": int(remaining_raw) if remaining_raw and remaining_raw.isdigit() else None,
            "reset_at": reset_at,
            "retry_after_seconds": retry_after_seconds,
        }

    @classmethod
    def _raise_if_rate_limited(cls, res: httpx.Response, context: str) -> None:
        if res.status_code not in (403, 429):
            return
        rl_info = cls._parse_rate_limit_headers(res.headers)
        api_message = ""
        try:
            if "application/json" in (res.headers.get("content-type") or "").lower():
                api_message = str(res.json().get("message") or "")
        except Exception:
            pass
        lower_msg = api_message.lower()

        is_secondary = (
            "secondary rate limit" in lower_msg
            or "abuse detection" in lower_msg
            or (res.status_code == 429 and rl_info.get("remaining") != 0 and rl_info.get("retry_after_seconds") is not None)
            or (res.headers.get("retry-after") is not None and rl_info.get("remaining") != 0)
        )
        if is_secondary:
            raise AppException(
                message=f"GitHub secondary rate limit triggered while {context}. Please try again shortly.",
                status_code=429,
                code="GITHUB_SECONDARY_RATE_LIMITED",
                details=rl_info,
            )

        if res.status_code == 429 or rl_info.get("remaining") == 0 or "rate limit" in lower_msg:
            raise AppException(
                message=f"GitHub API rate limit exceeded while {context}. Please try again shortly.",
                status_code=429,
                code="GITHUB_RATE_LIMITED",
                details=rl_info,
            )

    @classmethod
    async def _request_github_api(
        cls,
        method: str,
        url: str,
        *,
        headers: Dict[str, str],
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        secret_values: Tuple[Optional[str], ...] = (),
        context: str = "contacting GitHub",
    ) -> httpx.Response:
        """
        Executes a GitHub App API request with bounded retries (exponential backoff + jitter)
        for transient 5xx and network errors. Never retries 4xx or rate-limit responses.
        """
        last_exc: Optional[Exception] = None
        for attempt in range(cls.MAX_TRANSIENT_RETRIES + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    if method.upper() == "POST":
                        res = await client.post(url, headers=headers, params=params)
                    else:
                        res = await client.get(url, headers=headers, params=params)
            except httpx.RequestError as exc:
                last_exc = exc
                if attempt < cls.MAX_TRANSIENT_RETRIES:
                    delay = 0.35 * (2 ** attempt) + random.uniform(0.0, 0.25)
                    await asyncio.sleep(delay)
                    continue
                sanitized = cls._sanitize_error_text(str(exc), *secret_values)
                logger.error("GitHub API network failure while %s: %s", context, sanitized)
                raise BadRequestException(f"Network error while {context}: {sanitized}")

            if 500 <= res.status_code < 600 and attempt < cls.MAX_TRANSIENT_RETRIES:
                delay = 0.35 * (2 ** attempt) + random.uniform(0.0, 0.25)
                await asyncio.sleep(delay)
                continue

            return res

        sanitized = cls._sanitize_error_text(str(last_exc or "unknown error"), *secret_values)
        raise BadRequestException(f"GitHub API request failed while {context}: {sanitized}")

    @classmethod
    async def get_installation_details(cls, installation_id: str) -> Dict[str, Any]:
        """Fetches GitHub App installation metadata using an App JWT."""
        app_jwt = cls.generate_app_jwt()
        url = f"{cls.GITHUB_API_BASE}/app/installations/{installation_id}"

        res = await cls._request_github_api(
            "GET",
            url,
            headers=cls._app_headers(app_jwt),
            timeout=15.0,
            secret_values=(app_jwt,),
            context="looking up GitHub App installation",
        )

        if res.status_code == 200:
            return res.json()
        if res.status_code == 404:
            raise ForbiddenException(
                "GitHub App installation was not found or has been uninstalled. Please reconnect GitHub."
            )
        cls._raise_if_rate_limited(res, "looking up GitHub App installation")
        if res.status_code in (401, 403):
            raise ForbiddenException("GitHub App authentication failed or installation is suspended.")
        raise BadRequestException(f"GitHub App API error (status {res.status_code}).")

    @classmethod
    async def create_installation_access_token(
        cls, installation_id: str
    ) -> Tuple[str, datetime, Dict[str, Any]]:
        """Issues a short-lived installation access token (valid for 1 hour) from GitHub."""
        app_jwt = cls.generate_app_jwt()
        url = f"{cls.GITHUB_API_BASE}/app/installations/{installation_id}/access_tokens"

        res = await cls._request_github_api(
            "POST",
            url,
            headers=cls._app_headers(app_jwt),
            timeout=15.0,
            secret_values=(app_jwt,),
            context="creating GitHub installation token",
        )

        if res.status_code == 201:
            data = res.json()
            token = data.get("token")
            if not token:
                raise BadRequestException("GitHub did not return an installation access token.")
            expires_at = _parse_github_timestamp(data.get("expires_at"))
            return token, expires_at, data

        if res.status_code == 404:
            raise ForbiddenException(
                "GitHub App installation was revoked or removed. Please reconnect GitHub in Settings."
            )
        cls._raise_if_rate_limited(res, "creating GitHub installation token")
        if res.status_code in (401, 403, 422):
            msg = "GitHub App installation is suspended or lacks required permissions."
            try:
                err_msg = res.json().get("message")
                if err_msg:
                    msg = f"GitHub App error: {cls._sanitize_error_text(str(err_msg), app_jwt)}"
            except Exception:
                pass
            raise ForbiddenException(msg)
        raise BadRequestException(f"Failed to create GitHub installation token (HTTP {res.status_code}).")

    @classmethod
    async def list_installation_repositories(
        cls, installation_token: str, max_pages: int = 10
    ) -> List[Dict[str, Any]]:
        """Fetches all repositories accessible to the installation token with pagination."""
        repos: List[Dict[str, Any]] = []
        url = f"{cls.GITHUB_API_BASE}/installation/repositories"

        for page in range(1, max_pages + 1):
            res = await cls._request_github_api(
                "GET",
                url,
                headers=cls._token_headers(installation_token),
                params={"per_page": 100, "page": page},
                timeout=20.0,
                secret_values=(installation_token,),
                context="listing installation repositories",
            )

            if res.status_code == 401:
                raise UnauthorizedException("GitHub installation token expired or was revoked.")
            cls._raise_if_rate_limited(res, "syncing installation repositories")
            if res.status_code == 403:
                raise ForbiddenException("GitHub installation lacks permission to list repositories.")
            if res.status_code != 200:
                raise BadRequestException(f"Failed to list installation repositories (HTTP {res.status_code}).")

            payload = res.json()
            batch = payload.get("repositories", [])
            for item in batch:
                owner_obj = item.get("owner") or {}
                repos.append({
                    "github_repo_id": str(item.get("id")),
                    "owner": owner_obj.get("login") or "",
                    "name": item.get("name") or "",
                    "full_name": item.get("full_name") or "",
                    "html_url": item.get("html_url") or "",
                    "default_branch": item.get("default_branch") or "main",
                    "is_private": bool(item.get("private", False)),
                    "permissions_json": json.dumps(item.get("permissions") or {}),
                })

            total_count = payload.get("total_count", len(repos))
            if not batch or len(repos) >= total_count or len(batch) < 100:
                break

        return repos

    @classmethod
    async def sync_installation_for_user(
        cls,
        session: AsyncSession,
        user_id: str,
        installation_id: str,
    ) -> GitHubConnection:
        """
        Verifies installation with GitHub, issues an installation access token,
        syncs authorized repositories, and persists encrypted credentials for user_id.
        """
        installation = await cls.get_installation_details(str(installation_id))
        if installation.get("id") is not None and str(installation.get("id")) != str(installation_id):
            raise ForbiddenException("GitHub installation ID mismatch during verification.")
        if installation.get("suspended_at") or installation.get("suspended_by"):
            raise ForbiddenException(
                "This GitHub App installation is currently suspended on GitHub. Unsuspend it in GitHub settings and retry."
            )

        account = installation.get("account") or {}
        gh_user_id = str(account.get("id")) if account.get("id") is not None else None
        gh_username = account.get("login")
        account_type = account.get("type")
        account_avatar_url = account.get("avatar_url")
        repo_selection = installation.get("repository_selection") or "selected"
        permissions = installation.get("permissions") or {}

        token, expires_at, _ = await cls.create_installation_access_token(str(installation_id))
        authorized_repos = await cls.list_installation_repositories(token)

        now = datetime.now(timezone.utc)
        encrypted_token = encrypt_secret(token)
        scope_summary = ", ".join(sorted(f"{k}:{v}" for k, v in permissions.items()))[:255]

        conn_repo = GitHubConnectionRepository(session)
        existing_for_install = await conn_repo.get_by_installation_id(str(installation_id))
        for other in existing_for_install:
            if other.user_id != user_id and other.connection_status == "connected":
                raise ForbiddenException(
                    "This GitHub App installation is already connected to another RepoMind account."
                )

        conn = await conn_repo.upsert(
            user_id=user_id,
            github_user_id=gh_user_id,
            github_username=gh_username,
            encrypted_token=encrypted_token,
            scope=scope_summary or "github_app",
            auth_type="github_app",
            installation_id=str(installation_id),
            account_type=account_type,
            account_avatar_url=account_avatar_url,
            repository_selection=repo_selection,
            permissions_json=json.dumps(permissions),
            expires_at=expires_at,
            connection_status="connected",
            last_error=None,
            last_synced_at=now,
        )
        await conn_repo.replace_authorized_repositories(
            user_id=user_id,
            connection_id=conn.id,
            repositories=authorized_repos,
            synced_at=now,
        )
        await session.commit()
        await session.refresh(conn)
        with cls._token_cache_lock:
            cls._token_cache[str(installation_id)] = (token, expires_at)
        return conn

    @classmethod
    async def refresh_user_installation_token(
        cls,
        session: AsyncSession,
        conn: GitHubConnection,
        *,
        raise_on_error: bool = False,
    ) -> Optional[str]:
        """Refreshes an expired or missing installation access token for an existing connection."""
        if not conn.installation_id:
            return None
        cls.clear_token_cache(conn.installation_id)
        try:
            token, expires_at, token_meta = await cls.create_installation_access_token(conn.installation_id)
            conn.encrypted_access_token = encrypt_secret(token)
            conn.expires_at = expires_at
            conn.connection_status = "connected"
            conn.last_error = None
            if token_meta.get("repository_selection"):
                conn.repository_selection = token_meta["repository_selection"]
            if token_meta.get("permissions"):
                conn.permissions_json = json.dumps(token_meta["permissions"])
            await session.commit()
            with cls._token_cache_lock:
                cls._token_cache[str(conn.installation_id)] = (token, expires_at)
            return token
        except ForbiddenException as exc:
            conn.connection_status = "revoked"
            conn.last_error = exc.message[:500]
            conn.encrypted_access_token = None
            conn.expires_at = None
            await session.commit()
            cls.clear_token_cache(conn.installation_id)
            if raise_on_error:
                raise
            return None
        except Exception as exc:
            conn.last_error = str(exc)[:500]
            await session.commit()
            if raise_on_error:
                raise
            return None

    @classmethod
    async def get_access_token_for_user(
        cls,
        session: AsyncSession,
        user_id: str,
        *,
        raise_on_error: bool = False,
        force_refresh: bool = False,
    ) -> Optional[str]:
        """
        Resolves a valid GitHub access token for the given RepoMind user.
        Automatically refreshes expired GitHub App installation tokens and
        preserves legacy PAT/OAuth fallback for existing connections.
        """
        conn_repo = GitHubConnectionRepository(session)
        try:
            async with session.begin_nested():
                conn = await conn_repo.get_by_user_id(user_id)
        except SQLAlchemyError as db_exc:
            logger.warning(
                "GitHub connection lookup failed (run 'alembic upgrade head' if schema is pending): %s",
                db_exc,
            )
            # Safe fallback to legacy columns so existing PAT/OAuth continues working pre-migration
            try:
                async with session.begin_nested():
                    res = await session.execute(
                        text("SELECT encrypted_access_token FROM github_connections WHERE user_id = :uid LIMIT 1"),
                        {"uid": user_id},
                    )
                    row = res.first()
                    if row and row[0]:
                        return decrypt_secret(row[0])
            except Exception:
                pass
            return None

        if not conn:
            return None

        if conn.auth_type == "github_app" and conn.installation_id:
            if conn.connection_status in ("revoked", "suspended", "disconnected"):
                cls.clear_token_cache(conn.installation_id)
                if raise_on_error:
                    raise ForbiddenException(
                        conn.last_error
                        or "Your GitHub App connection was revoked or suspended. Please reconnect GitHub in Settings."
                    )
                return None

            now = datetime.now(timezone.utc)
            if not force_refresh:
                with cls._token_cache_lock:
                    cached = cls._token_cache.get(str(conn.installation_id))
                    if cached and cached[1] > now + timedelta(seconds=cls.TOKEN_REFRESH_BUFFER_SECONDS):
                        return cached[0]

            expires_at = _ensure_utc(conn.expires_at)
            if (
                not force_refresh
                and conn.encrypted_access_token
                and expires_at is not None
                and expires_at > now + timedelta(seconds=cls.TOKEN_REFRESH_BUFFER_SECONDS)
            ):
                decrypted = decrypt_secret(conn.encrypted_access_token)
                if decrypted:
                    with cls._token_cache_lock:
                        cls._token_cache[str(conn.installation_id)] = (decrypted, expires_at)
                    return decrypted

            return await cls.refresh_user_installation_token(
                session, conn, raise_on_error=raise_on_error
            )

        # Legacy PAT / OAuth fallback
        if conn.encrypted_access_token:
            return decrypt_secret(conn.encrypted_access_token)
        return None

    @classmethod
    async def execute_with_token_refresh(
        cls,
        session: AsyncSession,
        user_id: str,
        operation: Callable[[Optional[str]], Awaitable[Any]],
        *,
        raise_on_error: bool = False,
    ) -> Any:
        """
        Executes an async GitHub operation with the user's token and retries
        exactly once after refreshing the installation token on HTTP 401.
        """
        token = await cls.get_access_token_for_user(
            session, user_id, raise_on_error=raise_on_error
        )
        try:
            return await operation(token)
        except UnauthorizedException:
            if not token:
                raise
            refreshed = await cls.get_access_token_for_user(
                session,
                user_id,
                raise_on_error=raise_on_error,
                force_refresh=True,
            )
            if not refreshed:
                raise
            return await operation(refreshed)

    @classmethod
    def verify_webhook_signature(
        cls, payload_body: bytes, signature_header: Optional[str]
    ) -> bool:
        """Verifies GitHub X-Hub-Signature-256 HMAC signature using GITHUB_WEBHOOK_SECRET."""
        secret = settings.GITHUB_WEBHOOK_SECRET.strip()
        if not secret or not signature_header or not signature_header.startswith("sha256="):
            return False
        expected = "sha256=" + hmac.new(
            secret.encode("utf-8"),
            payload_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature_header)
