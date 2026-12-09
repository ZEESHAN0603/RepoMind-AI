import hashlib
import ipaddress
import math
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional, Union

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.config import settings
from app.core.logging import logger, redact_sensitive_text
from app.core.security import decode_token
from app.db.session import get_db
from app.models.operational_state import RateLimitBucket
from app.models.user import User


class DistributedRateLimiter:
    """
    PostgreSQL-backed distributed rate limiter safe across multiple backend instances.
    Uses atomic UPSERT on PostgreSQL and transactional row updates on SQLite.
    """

    @staticmethod
    def _hash_ip(raw_ip: str) -> str:
        # Hash client IP with app-level salt to avoid storing raw client IPs in the DB.
        digest = hashlib.sha256(f"{settings.JWT_SECRET}:{raw_ip}".encode("utf-8")).hexdigest()
        return digest[:24]

    @staticmethod
    def _parse_ip(raw: str) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
        cleaned = (raw or "").strip()
        if not cleaned or len(cleaned) > 64:
            return None
        try:
            return ipaddress.ip_address(cleaned)
        except ValueError:
            return None

    @staticmethod
    def _trusted_proxy_networks() -> List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]:
        networks: List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]] = []
        raw_list = settings.TRUSTED_PROXY_IPS
        if isinstance(raw_list, str):
            raw_list = [i.strip() for i in raw_list.split(",") if i.strip()]
        for entry in raw_list or []:
            try:
                networks.append(ipaddress.ip_network(str(entry).strip(), strict=False))
            except ValueError:
                continue
        return networks

    @classmethod
    def extract_client_ip(cls, request: Request) -> str:
        """
        Extracts and validates the client IP address.
        X-Forwarded-For is only consulted when the immediate peer (request.client.host)
        belongs to an explicitly configured TRUSTED_PROXY_IPS CIDR/address.
        """
        peer_host = request.client.host if request.client else ""
        peer_ip = cls._parse_ip(peer_host)
        trusted_nets = cls._trusted_proxy_networks()

        if peer_ip is not None and trusted_nets and any(peer_ip in net for net in trusted_nets):
            xff_raw = request.headers.get("X-Forwarded-For", "")
            if xff_raw:
                # Walk right-to-left through the proxy chain to find the rightmost untrusted client IP.
                candidates = [part.strip() for part in xff_raw.split(",") if part.strip()]
                last_valid: Optional[str] = None
                for part in reversed(candidates):
                    parsed = cls._parse_ip(part)
                    if parsed is None:
                        continue
                    if last_valid is None:
                        last_valid = str(parsed)
                    if not any(parsed in net for net in trusted_nets):
                        return str(parsed)
                if last_valid is not None:
                    return last_valid

        return str(peer_ip) if peer_ip is not None else "unknown"

    @classmethod
    def build_bucket_key(
        cls,
        request: Request,
        scope: str,
        *,
        ip_only: bool = False,
    ) -> str:
        """
        Builds a tenant-isolated bucket key using verified access-token user ID when
        available (unless ip_only=True), falling back to hashed client IP.
        """
        if ip_only:
            return f"ip:{cls._hash_ip(cls.extract_client_ip(request))}:{scope}"

        user_id: Optional[str] = getattr(request.state, "user_id", None)
        if not user_id:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
                if token:
                    try:
                        payload = decode_token(token)
                        if (
                            isinstance(payload, dict)
                            and payload.get("type") == "access"
                            and isinstance(payload.get("sub"), str)
                            and payload["sub"].strip()
                        ):
                            user_id = payload["sub"].strip()
                    except Exception:
                        user_id = None

        if user_id:
            return f"user:{user_id}:{scope}"

        client_ip = cls.extract_client_ip(request)
        return f"ip:{cls._hash_ip(client_ip)}:{scope}"

    @classmethod
    async def check_and_increment(
        cls,
        session: AsyncSession,
        *,
        bucket_key: str,
        max_requests: int,
        window_seconds: int,
        now: Optional[datetime] = None,
    ) -> tuple[bool, int, int]:
        """
        Atomically increments the request counter for bucket_key within the current window.
        Returns (allowed, current_count, retry_after_seconds).
        """
        current_time = now or datetime.now(timezone.utc)
        window_cutoff = current_time - timedelta(seconds=window_seconds)

        bind = session.get_bind()
        is_postgres = bind is not None and bind.dialect.name == "postgresql"

        if is_postgres:
            stmt = text(
                """
                INSERT INTO rate_limit_buckets (bucket_key, window_start, request_count, updated_at)
                VALUES (:bucket_key, :now_ts, 1, :now_ts)
                ON CONFLICT (bucket_key) DO UPDATE SET
                    request_count = CASE
                        WHEN rate_limit_buckets.window_start <= :cutoff_ts THEN 1
                        ELSE rate_limit_buckets.request_count + 1
                    END,
                    window_start = CASE
                        WHEN rate_limit_buckets.window_start <= :cutoff_ts THEN :now_ts
                        ELSE rate_limit_buckets.window_start
                    END,
                    updated_at = :now_ts
                RETURNING request_count, window_start
                """
            )
            row = (
                await session.execute(
                    stmt,
                    {
                        "bucket_key": bucket_key,
                        "now_ts": current_time,
                        "cutoff_ts": window_cutoff,
                    },
                )
            ).one()
            count = int(row[0])
            win_start = row[1]
        else:
            bucket = await session.get(RateLimitBucket, bucket_key)
            if bucket is None:
                bucket = RateLimitBucket(
                    bucket_key=bucket_key,
                    window_start=current_time,
                    request_count=1,
                    updated_at=current_time,
                )
                session.add(bucket)
                await session.flush()
                count = 1
                win_start = current_time
            else:
                ws = bucket.window_start
                if ws.tzinfo is None:
                    ws = ws.replace(tzinfo=timezone.utc)
                if ws <= window_cutoff:
                    bucket.window_start = current_time
                    bucket.request_count = 1
                else:
                    bucket.request_count += 1
                bucket.updated_at = current_time
                await session.flush()
                count = bucket.request_count
                win_start = bucket.window_start

        if win_start.tzinfo is None:
            win_start = win_start.replace(tzinfo=timezone.utc)
        elapsed = max(0.0, (current_time - win_start).total_seconds())
        retry_after = max(1, int(math.ceil(window_seconds - elapsed)))
        return (count <= max_requests), count, retry_after

    @classmethod
    async def cleanup_expired_buckets(
        cls,
        session: AsyncSession,
        *,
        ttl_seconds: Optional[int] = None,
        batch_size: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """
        Deletes expired RateLimitBucket rows in bounded batches to prevent unbounded table growth.
        Safe to retry; leaves active buckets untouched.
        """
        effective_ttl = max(
            settings.RATE_LIMIT_WINDOW_SECONDS,
            ttl_seconds if ttl_seconds is not None else settings.RATE_LIMIT_BUCKET_TTL_SECONDS,
        )
        effective_batch = max(
            1,
            batch_size if batch_size is not None else settings.RATE_LIMIT_BUCKET_CLEANUP_BATCH_SIZE,
        )
        current_time = now or datetime.now(timezone.utc)
        cutoff = current_time - timedelta(seconds=effective_ttl)

        stale_keys = (
            await session.execute(
                select(RateLimitBucket.bucket_key)
                .where(RateLimitBucket.updated_at < cutoff)
                .order_by(RateLimitBucket.updated_at.asc())
                .limit(effective_batch)
            )
        ).scalars().all()

        if not stale_keys:
            return 0

        result = await session.execute(
            delete(RateLimitBucket).where(RateLimitBucket.bucket_key.in_(list(stale_keys)))
        )
        await session.commit()
        return int(result.rowcount or 0)


async def _enforce_rate_limit(
    request: Request,
    db: AsyncSession,
    *,
    scope: str,
    limit_attr: Optional[str],
    default_limit: int,
    window_seconds: Optional[int],
    fail_open: Optional[bool],
    ip_only: bool,
) -> None:
    if not settings.RATE_LIMIT_ENABLED:
        return

    effective_limit = (
        int(getattr(settings, limit_attr, default_limit))
        if limit_attr
        else default_limit
    )
    effective_window = window_seconds or settings.RATE_LIMIT_WINDOW_SECONDS
    effective_fail_open = (
        settings.RATE_LIMIT_FAIL_OPEN_DEFAULT if fail_open is None else fail_open
    )
    bucket_key = DistributedRateLimiter.build_bucket_key(
        request, scope, ip_only=ip_only
    )

    try:
        allowed, _, retry_after = await DistributedRateLimiter.check_and_increment(
            db,
            bucket_key=bucket_key,
            max_requests=effective_limit,
            window_seconds=effective_window,
        )
        await db.commit()
    except Exception as exc:
        logger.warning(
            "Distributed rate limiter backend error for scope=%s fail_open=%s: %s",
            scope,
            effective_fail_open,
            redact_sensitive_text(str(exc)),
        )
        if effective_fail_open:
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "RATE_LIMIT_BACKEND_UNAVAILABLE",
                "message": "Rate limiting backend temporarily unavailable. Please retry shortly.",
            },
        )

    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "RATE_LIMIT_EXCEEDED",
                "message": f"Rate limit exceeded for {scope}. Please retry later.",
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


def rate_limit_dependency(
    *,
    scope: str,
    limit_attr: Optional[str] = None,
    default_limit: int = 60,
    window_seconds: Optional[int] = None,
    fail_open: Optional[bool] = None,
    ip_only: bool = False,
) -> Callable:
    """FastAPI dependency factory enforcing shared PostgreSQL-backed rate limits."""

    async def _enforce(
        request: Request,
        db: AsyncSession = Depends(get_db),
    ) -> None:
        await _enforce_rate_limit(
            request,
            db,
            scope=scope,
            limit_attr=limit_attr,
            default_limit=default_limit,
            window_seconds=window_seconds,
            fail_open=fail_open,
            ip_only=ip_only,
        )

    return _enforce


def authenticated_rate_limit_dependency(
    *,
    scope: str,
    limit_attr: Optional[str] = None,
    default_limit: int = 60,
    window_seconds: Optional[int] = None,
    fail_open: Optional[bool] = None,
) -> Callable:
    """
    FastAPI dependency factory that authenticates the user first via get_current_user,
    sets request.state.user_id, enforces the user-scoped rate limit, and returns the User.
    """

    async def _enforce_auth(
        request: Request,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        request.state.user_id = current_user.id
        await _enforce_rate_limit(
            request,
            db,
            scope=scope,
            limit_attr=limit_attr,
            default_limit=default_limit,
            window_seconds=window_seconds,
            fail_open=fail_open,
            ip_only=False,
        )
        return current_user

    return _enforce_auth
