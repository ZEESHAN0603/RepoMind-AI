import asyncio
from datetime import datetime, timedelta, timezone
import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.user import User
from app.services.usage_service import QuotaUsageService


async def _make_user(db: AsyncSession, email: str) -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        full_name="Quota Tester",
        password_hash="x",
    )
    db.add(user)
    await db.commit()
    return user


@pytest.mark.asyncio
async def test_dynamic_per_user_allocation_and_global_budget_enforcement(
    db_session: AsyncSession,
    monkeypatch,
):
    monkeypatch.setattr(settings, "GLOBAL_STORAGE_BUDGET_BYTES", 10_000)
    monkeypatch.setattr(settings, "QUOTA_MAX_STORAGE_BYTES", 8_000)
    monkeypatch.setattr(settings, "QUOTA_USER_MAX_SHARE_RATIO", 0.6)  # max 6000 per user
    monkeypatch.setattr(settings, "QUOTA_MAX_SNAPSHOT_SIZE_BYTES", 10_000)

    u1 = await _make_user(db_session, "b13-u1@repomind.ai")
    u2 = await _make_user(db_session, "b13-u2@repomind.ai")

    # U1 reserves and commits 5000 bytes (within 6000 ceiling and 10000 global budget)
    r1 = await QuotaUsageService.reserve_storage_bytes(
        db_session, u1.id, "repo-1", "k1", 5_000
    )
    assert await QuotaUsageService.commit_storage_reservation(db_session, r1.id, 5_000) is True
    # Idempotent retry of commit does not double-count
    assert await QuotaUsageService.commit_storage_reservation(db_session, r1.id, 5_000) is False

    # U1 cannot exceed its 60% per-user ceiling (5000 + 1500 = 6500 > 6000)
    with pytest.raises(AppException) as exc_user:
        await QuotaUsageService.reserve_storage_bytes(
            db_session, u1.id, "repo-1", "k2", 1_500
        )
    assert exc_user.value.code == "QUOTA_MAX_STORAGE_EXCEEDED"

    # U2's dynamic allocated quota reflects remaining global capacity (10000 - 5000 = 5000)
    u2_summary = await QuotaUsageService.get_usage_summary(db_session, u2.id)
    assert u2_summary["limits"]["allocated_storage_bytes"] == 5_000
    assert u2_summary["remaining"]["storage_bytes"] == 5_000

    # U2 reserves 4000 bytes, leaving only 1000 bytes globally
    r2 = await QuotaUsageService.reserve_storage_bytes(
        db_session, u2.id, "repo-2", "k3", 4_000
    )
    assert await QuotaUsageService.commit_storage_reservation(db_session, r2.id, 4_000) is True

    # U2 tries to reserve 1500 bytes (would be 5500 < 6000 user ceiling, but 5000+4000+1500 > 10000 global)
    with pytest.raises(AppException) as exc_global:
        await QuotaUsageService.reserve_storage_bytes(
            db_session, u2.id, "repo-2", "k4", 1_500
        )
    assert exc_global.value.code == "GLOBAL_STORAGE_BUDGET_EXCEEDED"


@pytest.mark.asyncio
async def test_reservation_rollback_expiry_and_b2_reconciliation(
    db_session: AsyncSession,
    monkeypatch,
):
    monkeypatch.setattr(settings, "GLOBAL_STORAGE_BUDGET_BYTES", 5_000)
    monkeypatch.setattr(settings, "QUOTA_MAX_STORAGE_BYTES", 5_000)
    monkeypatch.setattr(settings, "QUOTA_USER_MAX_SHARE_RATIO", 1.0)
    monkeypatch.setattr(settings, "QUOTA_MAX_SNAPSHOT_SIZE_BYTES", 5_000)

    u = await _make_user(db_session, "b13-roll@repomind.ai")

    # 1. Failed upload releases reservation cleanly without consuming stored_bytes
    r_fail = await QuotaUsageService.reserve_storage_bytes(
        db_session, u.id, "repo-r", "fail-key", 4_000
    )
    assert await QuotaUsageService.release_storage_reservation(db_session, r_fail.id) is True
    summary = await QuotaUsageService.get_usage_summary(db_session, u.id)
    assert summary["usage"]["stored_bytes"] == 0
    assert summary["usage"]["reserved_bytes"] == 0

    # 2. Expired reservation is automatically reclaimed
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    r_stale = await QuotaUsageService.reserve_storage_bytes(
        db_session, u.id, "repo-r", "stale-key", 4_000, now=past
    )
    await db_session.commit()
    assert r_stale.status == "pending"

    # New reservation at current time expires stale reservation and succeeds
    r_ok = await QuotaUsageService.reserve_storage_bytes(
        db_session, u.id, "repo-r", "ok-key", 4_000
    )
    assert await QuotaUsageService.commit_storage_reservation(db_session, r_ok.id, 4_000) is True

    # 3. Reconciliation with mocked B2 handles missing objects and never goes negative
    repo = Repository(
        id=str(uuid.uuid4()),
        owner_id=u.id,
        name="rec-repo",
        owner="tester",
        repository_url="https://github.com/tester/rec-repo",
    )
    db_session.add(repo)
    db_session.add_all([
        RepositorySnapshot(
            repository_id=repo.id,
            owner_id=u.id,
            snapshot_tag="s1",
            object_key="present-key",
            archive_size_bytes=1_200,
            status="completed",
        ),
        RepositorySnapshot(
            repository_id=repo.id,
            owner_id=u.id,
            snapshot_tag="s2",
            object_key="missing-key",
            archive_size_bytes=800,
            status="completed",
        ),
    ])
    await db_session.commit()

    class MockB2:
        is_configured = True

        async def head_object(self, key: str):
            if key == "present-key":
                return {"ContentLength": 1_200}
            return None

    rec = await QuotaUsageService.reconcile_user_usage_with_b2(
        db_session, u.id, MockB2()
    )
    assert rec["verified_snapshots"] == 1
    assert rec["missing_objects"] == 1
    assert rec["stored_bytes"] == 1_200


@pytest.mark.asyncio
async def test_usage_endpoint_exposes_only_own_storage_percentage(
    client: AsyncClient,
):
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "U1", "email": "b13-api@repomind.ai", "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "b13-api@repomind.ai", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    res = await client.get("/api/v1/users/me/usage", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert "allocated_storage_bytes" in data["limits"]
    assert "storage_usage_percent" in data["usage"]
    assert "storage_limit_reached" in data["usage"]
    assert "global_stored_bytes" not in data
    assert "global_stored_bytes" not in data["usage"]
