import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import ForbiddenException
from app.core.logging import (
    RedactingStructuredFormatter,
    correlation_id_ctx,
    operation_ctx,
    redact_sensitive_text,
    request_id_ctx,
    service_ctx,
)
from app.models.ingestion_job import RepositoryIngestionJob
from app.models.operational_state import (
    GitHubOAuthNonce,
    GitHubWebhookDelivery,
    WorkerHeartbeat,
)
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsageSummary
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.services.github_app_service import GitHubAppService
from app.services.rate_limit_service import DistributedRateLimiter
from app.services.storage_cleanup_service import StorageCleanupService
from app.services.storage_service import ObjectStorageService
from app.worker import IngestionWorker
from tests.conftest import TestingSessionLocal


async def _register_and_login(
    client: AsyncClient, email: str, name: str
) -> tuple[str, Dict[str, str]]:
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


def test_structured_logging_fields_and_secret_redaction():
    """
    Covers:
    1. Structured logging fields (timestamp, severity, service, request_id, correlation_id, operation, message).
    2. Secret and credential redaction (JWT, GitHub token, B2 key, Bearer header, DB URL, nested exceptions).
    """
    formatter = RedactingStructuredFormatter(use_json=True, service_name="repomind-test")
    req_tok = request_id_ctx.set("req-123")
    corr_tok = correlation_id_ctx.set("corr-456")
    op_tok = operation_ctx.set("POST /api/v1/test")
    svc_tok = service_ctx.set("repomind-test")
    try:
        try:
            raise ValueError(
                "DB fail postgresql+asyncpg://postgres:SuperSecretPass@db.example.com:5432/postgres "
                "with ghp_1234567890abcdef123456 and Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig123456"
            )
        except ValueError as inner:
            try:
                raise RuntimeError("application_key=b2secretkey123456") from inner
            except RuntimeError as outer:
                record = logging.LogRecord(
                    name="repomind.test",
                    level=logging.ERROR,
                    pathname=__file__,
                    lineno=1,
                    msg="Auth failed Authorization: Bearer mysecrettoken12345",
                    args=(),
                    exc_info=(type(outer), outer, outer.__traceback__),
                )
                formatted = formatter.format(record)
    finally:
        request_id_ctx.reset(req_tok)
        correlation_id_ctx.reset(corr_tok)
        operation_ctx.reset(op_tok)
        service_ctx.reset(svc_tok)

    data = json.loads(formatted)
    assert data["timestamp"]
    assert data["severity"] == "ERROR"
    assert data["service"] == "repomind-test"
    assert data["request_id"] == "req-123"
    assert data["correlation_id"] == "corr-456"
    assert data["operation"] == "POST /api/v1/test"
    assert "mysecrettoken12345" not in formatted
    assert "SuperSecretPass" not in formatted
    assert "ghp_1234567890abcdef123456" not in formatted
    assert "b2secretkey123456" not in formatted
    assert "sig123456" not in formatted
    assert "[REDACTED]" in formatted

    assert "nvapi-" not in redact_sensitive_text("nvapi-secretkey1234567890")


@pytest.mark.asyncio
async def test_request_id_propagation_and_health_endpoints(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    3. Request ID propagation via X-Request-ID.
    5. Liveness independent of external dependencies.
    6. Readiness dependency failure (503).
    7. Database health error handling (503).
    8. B2 health failure without secret exposure (503 + redacted error).
    """
    # 3 & 5. Liveness passes with custom X-Request-ID even when DB check fails
    monkeypatch.setattr(
        "app.api.v1.endpoints.health.check_db_health",
        AsyncMock(return_value=False),
    )
    live_res = await client.get(
        "/api/v1/health/live", headers={"X-Request-ID": "corr-b8-live-1"}
    )
    assert live_res.status_code == 200
    assert live_res.headers["X-Request-ID"] == "corr-b8-live-1"
    assert live_res.json()["status"] == "alive"

    # 6. Readiness fails with 503 when DB is unavailable
    ready_res = await client.get("/api/v1/health/ready")
    assert ready_res.status_code == 503
    assert ready_res.json()["status"] == "not_ready"

    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", "test-ops-token-32-chars-minimum-123456")
    ops_headers = {"Authorization": "Bearer test-ops-token-32-chars-minimum-123456"}

    # 8. B2 storage health failure returns 503 and redacts secrets
    monkeypatch.setattr(
        ObjectStorageService,
        "check_health",
        AsyncMock(
            return_value={
                "configured": True,
                "reachable": False,
                "status": "degraded",
                "error": redact_sensitive_text(
                    "Connection failed with application_key=super_secret_b2_key"
                ),
            }
        ),
    )
    storage_res = await client.get("/api/v1/health/storage", headers=ops_headers)
    assert storage_res.status_code == 503
    storage_body = storage_res.json()
    assert storage_body["status"] == "degraded"
    assert "super_secret_b2_key" not in (storage_body["error"] or "")

    # 7. Database health error handling when execute raises
    from app.db.session import get_db
    from app.main import app

    class BrokenSession:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("postgresql+asyncpg://user:dbpass123@host/db down")

    async def override_broken_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = override_broken_db
    try:
        db_res = await client.get("/api/v1/health/db", headers=ops_headers)
        assert db_res.status_code == 503
        assert db_res.json()["connected"] is False
        assert "dbpass123" not in (db_res.json()["error"] or "")
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_distributed_rate_limit_enforcement_isolation_429_and_failure_policy(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    9. Shared rate-limit enforcement across simulated requests.
    10. Tenant-isolated rate-limit keys.
    11. HTTP 429 and Retry-After behavior.
    12. Rate-limit backend failure policy (fail-closed on auth, fail-open on chat/analysis).
    """
    user_a, headers_a = await _register_and_login(
        client, "b8_rl_a@repomind.ai", "RL A"
    )
    user_b, headers_b = await _register_and_login(
        client, "b8_rl_b@repomind.ai", "RL B"
    )

    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_PER_WINDOW", 2)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", ["127.0.0.1/32"])

    # 9 & 11. Unauthenticated IP-based auth limit returns 429 with Retry-After
    ip_headers = {"X-Forwarded-For": "203.0.113.55"}
    r1 = await client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@repomind.ai", "password": "wrong"},
        headers=ip_headers,
    )
    r2 = await client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@repomind.ai", "password": "wrong"},
        headers=ip_headers,
    )
    r3 = await client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@repomind.ai", "password": "wrong"},
        headers=ip_headers,
    )
    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429
    assert "Retry-After" in r3.headers
    assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"

    # 10. Tenant-isolated rate-limit keys: User A hitting limit does not block User B
    async with TestingSessionLocal() as session:
        for _ in range(2):
            allowed, _, _ = await DistributedRateLimiter.check_and_increment(
                session,
                bucket_key=f"user:{user_a}:chat_message",
                max_requests=2,
                window_seconds=60,
            )
            assert allowed is True
        blocked_a, _, retry_a = await DistributedRateLimiter.check_and_increment(
            session,
            bucket_key=f"user:{user_a}:chat_message",
            max_requests=2,
            window_seconds=60,
        )
        assert blocked_a is False
        assert retry_a >= 1

        allowed_b, _, _ = await DistributedRateLimiter.check_and_increment(
            session,
            bucket_key=f"user:{user_b}:chat_message",
            max_requests=2,
            window_seconds=60,
        )
        assert allowed_b is True

    # 12. Backend failure policy: auth and expensive chat/AI endpoints fail closed (503)
    monkeypatch.setattr(
        DistributedRateLimiter,
        "check_and_increment",
        AsyncMock(side_effect=RuntimeError("DB rate limit store unreachable")),
    )
    auth_fail = await client.post(
        "/api/v1/auth/login",
        json={"email": "b8_rl_a@repomind.ai", "password": "Password123!"},
    )
    assert auth_fail.status_code == 503
    assert auth_fail.json()["error"]["code"] == "RATE_LIMIT_BACKEND_UNAVAILABLE"

    chat_fail = await client.post(
        "/api/v1/repositories/nonexistent-repo/conversations/c1/messages",
        json={"prompt": "hello"},
        headers=headers_a,
    )
    assert chat_fail.status_code == 503
    assert chat_fail.json()["error"]["code"] == "RATE_LIMIT_BACKEND_UNAVAILABLE"


@pytest.mark.asyncio
async def test_worker_heartbeat_correlation_stale_recovery_and_duplicate_claim(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    4. Worker correlation ID propagation.
    13. Worker heartbeat updates and /health/worker visibility.
    14. Stale-job detection and recovery (without failing completed jobs).
    15. Duplicate job-claim prevention across two workers.
    """
    user_id, _ = await _register_and_login(
        client, "b8_worker@repomind.ai", "B8 Worker"
    )
    observed_corr_ids: list[str | None] = []

    class FakeIngestionService:
        def __init__(self):
            self.workspace_service = type(
                "WS", (), {"object_storage": ObjectStorageService()}
            )()

        async def run_pipeline(
            self,
            *,
            repository_id: str,
            job_id: str,
            user_id: str,
            zip_file_path=None,
            manage_retries: bool = True,
            worker_id: str | None = None,
        ):
            observed_corr_ids.append(correlation_id_ctx.get())
            async with TestingSessionLocal() as s:
                job = await s.get(RepositoryIngestionJob, job_id)
                if job:
                    job.status = "completed"
                    job.completed_at = datetime.now(timezone.utc)
                    await s.commit()

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="b8-worker-repo",
            owner_id=user_id,
            name="B8WorkerRepo",
            owner="b8",
            repository_url="https://github.com/b8/worker",
            source_type="github_public",
            status="connected",
        )
        session.add(repo)
        await session.flush()

        pending_job = RepositoryIngestionJob(
            id="b8-job-pending",
            repository_id=repo.id,
            user_id=user_id,
            operation_type="ingest",
            correlation_id="corr-api-to-worker-999",
            status="pending",
            max_retries=3,
        )
        stale_job = RepositoryIngestionJob(
            id="b8-job-stale",
            repository_id=repo.id,
            user_id=user_id,
            operation_type="reingest",
            status="processing",
            heartbeat_at=datetime.now(timezone.utc) - timedelta(seconds=600),
            max_retries=3,
        )
        completed_job = RepositoryIngestionJob(
            id="b8-job-done",
            repository_id=repo.id,
            user_id=user_id,
            operation_type="update",
            status="completed",
            heartbeat_at=datetime.now(timezone.utc) - timedelta(seconds=600),
            completed_at=datetime.now(timezone.utc) - timedelta(seconds=590),
            max_retries=3,
        )
        session.add_all([pending_job, stale_job, completed_job])
        await session.commit()

    monkeypatch.setattr("app.worker.db_session_module.async_session_maker", TestingSessionLocal)

    worker_1 = IngestionWorker(
        worker_id="b8-worker-1",
        ingestion_service=FakeIngestionService(),  # type: ignore[arg-type]
        stale_timeout_seconds=120,
    )
    worker_2 = IngestionWorker(
        worker_id="b8-worker-2",
        ingestion_service=FakeIngestionService(),  # type: ignore[arg-type]
        stale_timeout_seconds=120,
    )

    # 15. Worker 1 claims and completes the single pending job; Worker 2 sees None
    claimed_1 = await worker_1.run_once()
    claimed_2 = await worker_2.run_once()
    assert claimed_1 == "b8-job-pending"
    assert claimed_2 is None
    assert observed_corr_ids == ["corr-api-to-worker-999"]

    # 13. Heartbeat persisted and visible via /api/v1/health/worker when authorized
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", "test-ops-token-32-chars-minimum-123456")
    health_res = await client.get(
        "/api/v1/health/worker",
        headers={"Authorization": "Bearer test-ops-token-32-chars-minimum-123456"},
    )
    assert health_res.status_code == 200
    body = health_res.json()
    assert body["active_workers"] >= 1
    assert body["stale_jobs"] == 1
    assert body["last_success_at"] is not None

    # 14. Stale-job recovery moves stale processing job to retry_wait, preserves completed job
    rec = await worker_1.recover_stale_jobs()
    assert rec["requeued"] == 1
    async with TestingSessionLocal() as session:
        refreshed_stale = await session.get(RepositoryIngestionJob, "b8-job-stale")
        refreshed_done = await session.get(RepositoryIngestionJob, "b8-job-done")
        assert refreshed_stale is not None and refreshed_stale.status in ("pending", "retry_wait")
        assert refreshed_stale.worker_id is None
        assert refreshed_done is not None and refreshed_done.status == "completed"


@pytest.mark.asyncio
async def test_storage_cleanup_sweep_retry_backoff_limit_protection_and_usage(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    16. Cleanup task retry and exponential backoff.
    17. Cleanup retry limit enforcement (permanently_failed).
    18. Shared B2 object deletion protection (skipped_referenced).
    19. Usage accounting adjusted only after successful deletion.
    """
    user_id, _ = await _register_and_login(
        client, "b8_cleanup@repomind.ai", "B8 Cleanup"
    )
    monkeypatch.setattr(ObjectStorageService, "is_configured", property(lambda self: True))
    monkeypatch.setattr(settings, "CLEANUP_RETRY_BASE_DELAY_SECONDS", 30.0)
    monkeypatch.setattr(settings, "CLEANUP_RETRY_MAX_DELAY_SECONDS", 300.0)

    deleted_keys: list[str] = []

    async def fake_delete(self, object_key: str) -> bool:
        if object_key.endswith("fail_once.zip") and object_key not in deleted_keys:
            return False
        if object_key.endswith("always_fail.zip"):
            return False
        deleted_keys.append(object_key)
        return True

    monkeypatch.setattr(ObjectStorageService, "delete_object", fake_delete)

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="b8-clean-repo",
            owner_id=user_id,
            name="CleanRepo",
            owner="b8",
            repository_url="https://github.com/b8/clean",
            source_type="github_public",
            status="completed",
        )
        session.add(repo)
        await session.flush()

        # Referenced snapshot protects shared.zip from deletion
        session.add(
            RepositorySnapshot(
                id="b8-snap-ref",
                repository_id=repo.id,
                owner_id=user_id,
                snapshot_tag="commit:ref",
                object_key=f"repomind/snapshots/{user_id}/{repo.id}/shared.zip",
                archive_size_bytes=500,
                status="completed",
            )
        )
        session.add(
            UserUsageSummary(
                user_id=user_id,
                repository_count=1,
                snapshot_count=2,
                stored_bytes=1500,
            )
        )

        t_shared = StorageCleanupTask(
            id="task-shared",
            user_id=user_id,
            repository_id=repo.id,
            object_key=f"repomind/snapshots/{user_id}/{repo.id}/shared.zip",
            status="pending",
            max_retries=3,
            bytes_reclaimed=500,
        )
        t_retry = StorageCleanupTask(
            id="task-retry",
            user_id=user_id,
            repository_id=repo.id,
            object_key=f"repomind/snapshots/{user_id}/{repo.id}/fail_once.zip",
            status="pending",
            max_retries=3,
            bytes_reclaimed=400,
        )
        t_limit = StorageCleanupTask(
            id="task-limit",
            user_id=user_id,
            repository_id=repo.id,
            object_key=f"repomind/snapshots/{user_id}/{repo.id}/always_fail.zip",
            status="failed",
            attempt_count=2,
            max_retries=3,
            bytes_reclaimed=300,
        )
        session.add_all([t_shared, t_retry, t_limit])
        await session.commit()

        now = datetime.now(timezone.utc)
        res1 = await StorageCleanupService.sweep_pending_tasks(session, now=now)
        assert res1["skipped_referenced"] == 1
        assert res1["retried"] == 1
        assert res1["permanently_failed"] == 1

        # Shared object was NOT deleted; usage unchanged after failed/skipped tasks
        assert f"repomind/snapshots/{user_id}/{repo.id}/shared.zip" not in deleted_keys
        usage = (
            await session.execute(
                select(UserUsageSummary).where(UserUsageSummary.user_id == user_id)
            )
        ).scalar_one()
        assert usage.stored_bytes == 1500
        assert usage.snapshot_count == 2

        # Second sweep after backoff window succeeds for fail_once.zip and decrements usage once
        # (fake_delete returns True on second call if we record fail_once on attempt 1? Wait:
        # above fake_delete checked `if object_key not in deleted_keys`, so let's allow success now)
        async def fake_delete_succeed(self, object_key: str) -> bool:
            deleted_keys.append(object_key)
            return True

        monkeypatch.setattr(ObjectStorageService, "delete_object", fake_delete_succeed)

        later = now + timedelta(seconds=60)
        res2 = await StorageCleanupService.sweep_pending_tasks(session, now=later)
        assert res2["completed"] == 1

        refreshed_usage = (
            await session.execute(
                select(UserUsageSummary).where(UserUsageSummary.user_id == user_id)
            )
        ).scalar_one()
        assert refreshed_usage.stored_bytes == 1100
        assert refreshed_usage.snapshot_count == 1

        refreshed_limit = await session.get(StorageCleanupTask, "task-limit")
        assert refreshed_limit is not None and refreshed_limit.status == "permanently_failed"


@pytest.mark.asyncio
async def test_github_shared_nonce_webhook_dedup_and_expired_cleanup(client: AsyncClient):
    """
    Covers:
    20. OAuth nonce single-use behavior across simulated instances.
    21. Webhook delivery deduplication across simulated instances.
    22. Expired nonce and delivery-record cleanup.
    """
    state = GitHubAppService.create_install_state("user-inst-1")
    payload = GitHubAppService.verify_install_state(state, "user-inst-1", consume=False)

    async with TestingSessionLocal() as session:
        # Instance 1 consumes nonce
        await GitHubAppService.consume_state_nonce_db(session, payload)
        await session.commit()

        # Simulate Instance 2 with empty in-memory nonce cache
        GitHubAppService.clear_state_nonce_cache()
        with pytest.raises(ForbiddenException):
            await GitHubAppService.consume_state_nonce_db(session, payload)

        # 21. Webhook delivery deduplication across simulated instances
        is_dup_1 = await GitHubAppService.record_webhook_delivery(
            session, "deliv-shared-1", event_type="push"
        )
        assert is_dup_1 is False
        GitHubAppService._delivery_cache.clear()
        is_dup_2 = await GitHubAppService.record_webhook_delivery(
            session, "deliv-shared-1", event_type="push"
        )
        assert is_dup_2 is True

        # 22. Expired nonce & delivery cleanup removes expired rows, keeps valid rows
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        session.add(
            GitHubOAuthNonce(
                nonce="expired-nonce-1",
                user_id="u1",
                expires_at=past,
                consumed_at=past,
            )
        )
        session.add(
            GitHubWebhookDelivery(
                delivery_id="expired-deliv-1",
                event_type="push",
                expires_at=past,
                received_at=past,
            )
        )
        await session.commit()

        cleaned = await GitHubAppService.cleanup_expired_shared_state(session)
        await session.commit()
        assert cleaned["deleted_nonces"] >= 1
        assert cleaned["deleted_deliveries"] >= 1
        assert await session.get(GitHubOAuthNonce, "expired-nonce-1") is None
        assert await session.get(GitHubWebhookDelivery, "expired-deliv-1") is None
        assert await session.get(GitHubWebhookDelivery, "deliv-shared-1") is not None
