import hashlib
import hmac
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from app.ai.nvidia_provider import NvidiaProvider
from app.core.config import Settings, settings
from app.core.security import create_access_token, create_refresh_token
from app.db.session import get_db
from app.main import app
from app.models.operational_state import RateLimitBucket
from app.models.repository import Repository
from app.services.rate_limit_service import DistributedRateLimiter
from app.worker import IngestionWorker
from tests.conftest import TestingSessionLocal


OPS_TOKEN = "ops-secret-token-for-b8-security-tests-32chars"


async def _register_and_login(
    client: AsyncClient, email: str, name: str
) -> tuple[str, dict[str, str]]:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": name, "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    me = await client.get("/api/v1/users/me", headers=headers)
    return me.json()["id"], headers


@pytest.mark.asyncio
async def test_public_health_endpoints_minimal_and_no_sensitive_info(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers #1 and #4: Public health endpoints return minimal status without infra/env details."""
    monkeypatch.setattr("app.api.v1.endpoints.health.check_db_health", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "app.api.v1.endpoints.health.ObjectStorageService.check_health",
        AsyncMock(return_value={"configured": True, "reachable": True, "status": "healthy", "error": None}),
    )

    for path in ("/health", "/api/v1/health", "/api/v1/health/live", "/api/v1/health/ready"):
        res = await client.get(path)
        assert res.status_code == 200
        body = res.json()
        for forbidden_key in (
            "environment",
            "details",
            "migration_revision",
            "workers",
            "queue",
            "cleanup_tasks",
            "available_models",
        ):
            assert forbidden_key not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/health/worker",
        "/api/v1/health/worker",
        "/api/v1/health/db",
        "/api/v1/health/storage",
        "/api/v1/health/ai-providers",
    ],
)
async def test_protected_health_endpoints_reject_unauthorized(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
):
    """Covers #2: Detailed operational endpoints reject missing, unconfigured, or wrong ops tokens."""
    # Unconfigured ops token -> 401 fail-closed
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", "")
    res_unconfigured = await client.get(path)
    assert res_unconfigured.status_code == 401

    # Configured ops token, missing/wrong header -> 401
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", OPS_TOKEN)
    assert (await client.get(path)).status_code == 401
    assert (
        await client.get(path, headers={"Authorization": "Bearer wrong-token"})
    ).status_code == 401


@pytest.mark.asyncio
async def test_protected_health_endpoints_allow_valid_ops_token(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers #3: Valid internal operations bearer token grants access to diagnostic endpoints."""
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", OPS_TOKEN)
    ops_headers = {"Authorization": f"Bearer {OPS_TOKEN}"}

    for path in (
        "/health/worker",
        "/api/v1/health/worker",
        "/api/v1/health/db",
        "/api/v1/health/storage",
    ):
        res = await client.get(path, headers=ops_headers)
        assert res.status_code in (200, 503)


def test_production_config_requires_strong_ops_health_token():
    """Production configuration validation enforces a strong, independent OPS_HEALTH_TOKEN."""
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET="x9K!mP2qL8vR4tZ7wN3yB6cF1hJ5kM0s",
            GITHUB_TOKEN_ENCRYPTION_KEY="a8L@nQ3rT5vX9zB2cM4kL7jH1fD6gS0p",
            OPS_HEALTH_TOKEN="",
        )


@pytest.mark.asyncio
async def test_worker_health_db_failure_returns_sanitized_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers #5: Both /health/worker and /api/v1/health/worker return sanitized 503 on DB error."""
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", OPS_TOKEN)
    ops_headers = {"Authorization": f"Bearer {OPS_TOKEN}"}

    class BrokenSession:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("postgresql+asyncpg://postgres:SecretPass99@db.internal:5432/postgres")

    async def override_broken_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = override_broken_db
    try:
        res_v1 = await client.get("/api/v1/health/worker", headers=ops_headers)
        assert res_v1.status_code == 503
        assert res_v1.json()["status"] == "degraded"
        assert "SecretPass99" not in res_v1.text

        res_root = await client.get("/health/worker", headers=ops_headers)
        assert res_root.status_code == 503
        assert res_root.json()["status"] == "degraded"
        assert "SecretPass99" not in res_root.text
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_ai_provider_upstream_errors_are_redacted():
    """Covers #6: NVIDIA upstream error bodies and API keys are never leaked by check_health."""
    provider = NvidiaProvider(api_key="nvapi-super-secret-key-123456")

    async def fake_get(path: str):
        return httpx.Response(
            status_code=500,
            text="Upstream error with Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig and nvapi-super-secret-key-123456",
        )

    provider._client.get = fake_get  # type: ignore[method-assign]
    health = await provider.check_health()
    await provider.close()

    assert health.is_available is False
    assert "nvapi-super-secret-key-123456" not in (health.error_message or "")
    assert "eyJhbGci" not in (health.error_message or "")
    assert health.error_message == "NVIDIA /models returned HTTP 500."

    sanitized = provider._sanitize_error_text(
        "Failed postgresql://user:TopSecretPass@host/db with nvapi-super-secret-key-123456"
    )
    assert "TopSecretPass" not in sanitized
    assert "nvapi-super-secret-key-123456" not in sanitized


def _fake_request(
    *,
    peer_host: str = "198.51.100.10",
    headers: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(host=peer_host) if peer_host else None,
        headers=headers or {},
        state=SimpleNamespace(),
    )


def test_forwarded_ip_trust_and_malformed_handling(monkeypatch: pytest.MonkeyPatch):
    """Covers #7, #8, #9: Spoofed X-Forwarded-For is ignored unless peer is a trusted proxy."""
    # 7. Untrusted peer: X-Forwarded-For must be ignored
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", [])
    req1 = _fake_request(peer_host="198.51.100.10", headers={"X-Forwarded-For": "203.0.113.1"})
    req2 = _fake_request(peer_host="198.51.100.10", headers={"X-Forwarded-For": "203.0.113.2"})
    assert DistributedRateLimiter.extract_client_ip(req1) == "198.51.100.10"  # type: ignore[arg-type]
    assert DistributedRateLimiter.build_bucket_key(req1, "auth_login") == DistributedRateLimiter.build_bucket_key(req2, "auth_login")  # type: ignore[arg-type]

    # 8. Trusted proxy CIDR: rightmost untrusted IP in chain is selected
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", ["10.0.0.0/8", "172.16.0.0/12"])
    req_trusted = _fake_request(
        peer_host="10.1.2.3",
        headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.45, 172.16.0.5"},
    )
    assert DistributedRateLimiter.extract_client_ip(req_trusted) == "203.0.113.45"  # type: ignore[arg-type]

    # 9. Malformed / empty X-Forwarded-For falls back safely to peer IP
    req_malformed = _fake_request(
        peer_host="10.1.2.3",
        headers={"X-Forwarded-For": "not-an-ip, , <script>alert(1)</script>"},
    )
    assert DistributedRateLimiter.extract_client_ip(req_malformed) == "10.1.2.3"  # type: ignore[arg-type]

    # Malformed peer host falls back safely to "unknown"
    req_bad_peer = _fake_request(peer_host="invalid-host", headers={"X-Forwarded-For": "203.0.113.45"})
    assert DistributedRateLimiter.extract_client_ip(req_bad_peer) == "unknown"  # type: ignore[arg-type]


def test_bucket_identity_rejects_refresh_tokens_and_enforces_ip_only_on_auth(
    monkeypatch: pytest.MonkeyPatch,
):
    """Covers #10 and #11: Refresh tokens cannot create user buckets; ip_only ignores JWTs."""
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", [])
    refresh_tok = create_refresh_token("user-refresh-victim")
    access_tok = create_access_token("user-access-123")

    req_with_refresh = _fake_request(
        peer_host="198.51.100.20",
        headers={"Authorization": f"Bearer {refresh_tok}"},
    )
    key_refresh = DistributedRateLimiter.build_bucket_key(req_with_refresh, "chat_message")  # type: ignore[arg-type]
    assert key_refresh.startswith("ip:")
    assert "user-refresh-victim" not in key_refresh

    req_with_access = _fake_request(
        peer_host="198.51.100.20",
        headers={"Authorization": f"Bearer {access_tok}"},
    )
    key_ip_only = DistributedRateLimiter.build_bucket_key(
        req_with_access, "auth_login", ip_only=True  # type: ignore[arg-type]
    )
    assert key_ip_only.startswith("ip:")
    assert "user-access-123" not in key_ip_only


@pytest.mark.asyncio
async def test_auth_failure_before_rate_limit_and_zip_disk_writes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """Covers #12 and #16: Unauthenticated requests fail 401 before rate-limit DB writes or ZIP disk writes."""
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)

    called_create_temp = False

    def spy_create_temp(*args, **kwargs):
        nonlocal called_create_temp
        called_create_temp = True
        return tmp_path

    monkeypatch.setattr(
        "app.api.v1.endpoints.repositories.workspace_service.create_temp_dir",
        spy_create_temp,
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.py", "print('hi')")

    res = await client.post(
        "/api/v1/repositories/upload",
        files={"file": ("repo.zip", buf.getvalue(), "application/zip")},
    )
    assert res.status_code == 401
    assert called_create_temp is False

    # Verify no rate_limit_buckets row was created for the unauthenticated request
    async with TestingSessionLocal() as session:
        rows = (
            await session.execute(
                select(RateLimitBucket).where(
                    RateLimitBucket.bucket_key.like("%:repository_ingest")
                )
            )
        ).scalars().all()
        assert rows == []


@pytest.mark.asyncio
async def test_zip_upload_rate_limit_blocks_before_disk_write(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """Covers #16: Exceeding rate limit or backend failure on ZIP upload blocks before writing to disk."""
    _, headers = await _register_and_login(client, "b8_zip_rl@repomind.ai", "Zip RL")
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_INGEST_PER_WINDOW", 0)

    called_create_temp = False

    def spy_create_temp(*args, **kwargs):
        nonlocal called_create_temp
        called_create_temp = True
        return tmp_path

    monkeypatch.setattr(
        "app.api.v1.endpoints.repositories.workspace_service.create_temp_dir",
        spy_create_temp,
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.py", "print('hi')")

    res = await client.post(
        "/api/v1/repositories/upload",
        headers=headers,
        files={"file": ("repo.zip", buf.getvalue(), "application/zip")},
    )
    assert res.status_code == 429
    assert called_create_temp is False


@pytest.mark.asyncio
async def test_ownership_and_newly_protected_endpoints_enforce_limits_and_fail_closed(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers #13, #14, #15: Ownership checks remain effective; newly protected endpoints enforce 429 and fail-closed 503."""
    user_a, headers_a = await _register_and_login(client, "b8_sec_a@repomind.ai", "Sec A")
    _, headers_b = await _register_and_login(client, "b8_sec_b@repomind.ai", "Sec B")

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="b8-sec-repo-1",
            owner_id=user_a,
            name="SecRepo",
            owner="seca",
            repository_url="https://github.com/seca/secrepo",
            source_type="github_public",
            status="completed",
        )
        session.add(repo)
        await session.commit()

    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_ANALYSIS_PER_WINDOW", 1)
    monkeypatch.setattr(settings, "RATE_LIMIT_INGEST_PER_WINDOW", 1)

    # 13. Ownership check: User B gets 403 on User A's repo
    forbidden = await client.post(
        f"/api/v1/repositories/{repo.id}/analyze",
        headers=headers_b,
    )
    assert forbidden.status_code == 403

    # 14. Newly protected endpoint (/analyze) enforces configured limit (1/window -> 2nd returns 429)
    monkeypatch.setattr(
        "app.api.v1.endpoints.code_intelligence.static_analysis_service.analyze_repository",
        AsyncMock(
            return_value={
                "repository_id": repo.id,
                "files_analyzed": 0,
                "files_parsed": 0,
                "files_partial": 0,
                "files_failed": 0,
                "files_skipped": 0,
                "symbols_extracted": 0,
                "endpoints_extracted": 0,
                "imports_exports_extracted": 0,
                "stats": {},
            }
        ),
    )
    ok_res = await client.post(f"/api/v1/repositories/{repo.id}/analyze", headers=headers_a)
    assert ok_res.status_code == 200
    rl_res = await client.post(f"/api/v1/repositories/{repo.id}/analyze", headers=headers_a)
    assert rl_res.status_code == 429

    # 15. Fail-closed policy on newly protected expensive endpoints when rate-limit store errors
    monkeypatch.setattr(
        DistributedRateLimiter,
        "check_and_increment",
        AsyncMock(side_effect=RuntimeError("rate limit DB unavailable")),
    )
    for method, path, body in [
        ("POST", f"/api/v1/repositories/{repo.id}/sync", None),
        ("POST", f"/api/v1/repositories/{repo.id}/documentation/generate", {}),
        ("POST", f"/api/v1/repositories/{repo.id}/updates/r1/explain", {"focus": "risk"}),
        ("POST", f"/api/v1/repositories/{repo.id}/index-embeddings", None),
    ]:
        resp = await client.request(method, path, headers=headers_a, json=body)
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "RATE_LIMIT_BACKEND_UNAVAILABLE"


@pytest.mark.asyncio
async def test_rate_limit_bucket_bounded_cleanup(monkeypatch: pytest.MonkeyPatch):
    """Covers #17: Expired rate-limit buckets are deleted in bounded batches while active buckets remain."""
    now = datetime.now(timezone.utc)
    expired_ts = now - timedelta(seconds=7200)
    active_ts = now - timedelta(seconds=30)

    async with TestingSessionLocal() as session:
        session.add_all(
            [
                RateLimitBucket(
                    bucket_key="expired-1",
                    window_start=expired_ts,
                    request_count=3,
                    updated_at=expired_ts,
                ),
                RateLimitBucket(
                    bucket_key="expired-2",
                    window_start=expired_ts,
                    request_count=2,
                    updated_at=expired_ts + timedelta(seconds=1),
                ),
                RateLimitBucket(
                    bucket_key="expired-3",
                    window_start=expired_ts,
                    request_count=1,
                    updated_at=expired_ts + timedelta(seconds=2),
                ),
                RateLimitBucket(
                    bucket_key="active-1",
                    window_start=active_ts,
                    request_count=4,
                    updated_at=active_ts,
                ),
            ]
        )
        await session.commit()

        # First bounded batch of 2 deletes only 2 expired buckets
        deleted_1 = await DistributedRateLimiter.cleanup_expired_buckets(
            session, ttl_seconds=3600, batch_size=2, now=now
        )
        assert deleted_1 == 2
        assert await session.get(RateLimitBucket, "active-1") is not None

        # Second batch deletes the remaining 1 expired bucket
        deleted_2 = await DistributedRateLimiter.cleanup_expired_buckets(
            session, ttl_seconds=3600, batch_size=2, now=now
        )
        assert deleted_2 == 1
        assert await session.get(RateLimitBucket, "expired-3") is None
        assert await session.get(RateLimitBucket, "active-1") is not None

    # Worker respects RATE_LIMIT_BUCKET_CLEANUP_ENABLED=False
    monkeypatch.setattr("app.worker.db_session_module.async_session_maker", TestingSessionLocal)
    monkeypatch.setattr(settings, "RATE_LIMIT_BUCKET_CLEANUP_ENABLED", False)
    worker = IngestionWorker(worker_id="b8-cleanup-test-worker")
    assert await worker.run_rate_limit_cleanup_if_enabled() == 0


@pytest.mark.asyncio
async def test_rate_limit_cleanup_independent_of_b2_cleanup_flag(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Rate-limit cleanup runs when RATE_LIMIT_BUCKET_CLEANUP_ENABLED=true and RATE_LIMIT_ENABLED=true
    even while CLEANUP_SWEEP_ENABLED=false, and B2 cleanup remains disabled.
    """
    monkeypatch.setattr("app.worker.db_session_module.async_session_maker", TestingSessionLocal)
    monkeypatch.setattr(settings, "CLEANUP_SWEEP_ENABLED", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_BUCKET_CLEANUP_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_BUCKET_TTL_SECONDS", 3600)

    now = datetime.now(timezone.utc)
    expired_ts = now - timedelta(seconds=7200)
    active_ts = now - timedelta(seconds=10)

    async with TestingSessionLocal() as session:
        session.add_all(
            [
                RateLimitBucket(
                    bucket_key="indep-expired-1",
                    window_start=expired_ts,
                    request_count=2,
                    updated_at=expired_ts,
                ),
                RateLimitBucket(
                    bucket_key="indep-active-1",
                    window_start=active_ts,
                    request_count=1,
                    updated_at=active_ts,
                ),
            ]
        )
        await session.commit()

    worker = IngestionWorker(worker_id="b8-indep-cleanup-worker")
    # B2 storage cleanup must remain disabled
    assert await worker.run_cleanup_sweep_if_enabled() is None
    # Rate-limit cleanup must run and remove only expired buckets
    deleted = await worker.run_rate_limit_cleanup_if_enabled()
    assert deleted >= 1

    async with TestingSessionLocal() as session:
        assert await session.get(RateLimitBucket, "indep-expired-1") is None
        assert await session.get(RateLimitBucket, "indep-active-1") is not None


@pytest.mark.asyncio
async def test_github_callbacks_rate_limiting_and_legacy_flow_behavior(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """
    Verifies:
    - Legacy GET /auth/github/callback enforces IP-only fail-closed rate limiting without Authorization.
    - GitHub App installation redirect (installation_id without auth) forwards to frontend /settings.
    - Legacy OAuth code+state without Authorization still returns 401 (no compatible SPA code-exchange flow).
    - POST /auth/github/app/callback remains authenticated (401 without Bearer) and rate-limited (429).
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_GITHUB_PER_WINDOW", 1)

    # 1. GET /callback with installation_id (no Authorization) forwards to frontend /settings, then 2nd request hits 429
    r1 = await client.get(
        "/api/v1/auth/github/callback",
        params={"installation_id": "12345", "state": "some-state", "setup_action": "install"},
        follow_redirects=False,
    )
    assert r1.status_code == 307
    assert "/settings?" in r1.headers["location"]
    assert "installation_id=12345" in r1.headers["location"]

    r2 = await client.get(
        "/api/v1/auth/github/callback",
        params={"code": "abc", "state": "xyz"},
        follow_redirects=False,
    )
    assert r2.status_code == 429

    # 2. With higher limit, legacy OAuth code+state without Authorization returns 401 (not unauthenticated state login)
    monkeypatch.setattr(settings, "RATE_LIMIT_GITHUB_PER_WINDOW", 10)
    unauth_legacy = await client.get(
        "/api/v1/auth/github/callback",
        params={"code": "abc", "state": "xyz"},
    )
    assert unauth_legacy.status_code == 401

    # 3. POST /auth/github/app/callback requires Authorization (401) and enforces user-scoped 429
    unauth_post = await client.post(
        "/api/v1/auth/github/app/callback",
        json={"installation_id": "12345", "state": "xyz", "setup_action": "install"},
    )
    assert unauth_post.status_code == 401

    _, headers = await _register_and_login(client, "b8_gh_cb@repomind.ai", "GH CB")
    monkeypatch.setattr(settings, "RATE_LIMIT_GITHUB_PER_WINDOW", 1)
    cb1 = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers,
        json={"installation_id": "12345", "state": "invalid-state", "setup_action": "install"},
    )
    assert cb1.status_code == 400
    cb2 = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers,
        json={"installation_id": "12345", "state": "invalid-state", "setup_action": "install"},
    )
    assert cb2.status_code == 429


@pytest.mark.asyncio
async def test_github_webhook_signature_and_dedup_intact(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers #18: GitHub webhook HMAC verification and delivery deduplication remain functional."""
    secret = "test-webhook-secret-12345"
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", secret)

    payload_bytes = json.dumps({"action": "ping", "installation": {"id": 999}}).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()

    # Invalid signature -> 403
    bad_res = await client.post(
        "/api/v1/auth/github/webhook",
        content=payload_bytes,
        headers={
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": "sha256=deadbeef",
            "X-GitHub-Delivery": "deliv-b8-sec-1",
        },
    )
    assert bad_res.status_code == 403

    # Valid signature -> 200 ok, second delivery -> duplicate
    good_res_1 = await client.post(
        "/api/v1/auth/github/webhook",
        content=payload_bytes,
        headers={
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": sig,
            "X-GitHub-Delivery": "deliv-b8-sec-2",
        },
    )
    assert good_res_1.status_code == 200
    assert good_res_1.json()["status"] == "ok"

    good_res_2 = await client.post(
        "/api/v1/auth/github/webhook",
        content=payload_bytes,
        headers={
            "X-GitHub-Event": "installation",
            "X-Hub-Signature-256": sig,
            "X-GitHub-Delivery": "deliv-b8-sec-2",
        },
    )
    assert good_res_2.status_code == 200
    assert good_res_2.json()["status"] == "duplicate"
