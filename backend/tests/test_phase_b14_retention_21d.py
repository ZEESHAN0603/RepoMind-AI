from datetime import datetime, timedelta, timezone
import uuid
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsageSummary
from app.models.user import User
from app.services.snapshot_history_service import SnapshotHistoryService
from app.services.storage_cleanup_service import StorageCleanupService
from app.services.workspace_service import WorkspaceService


@pytest.mark.asyncio
async def test_21_day_retention_boundary_and_active_protection(db_session: AsyncSession):
    assert settings.SNAPSHOT_RETENTION_MAX_AGE_DAYS == 21

    now = datetime.now(timezone.utc)
    user = User(id=str(uuid.uuid4()), email="b14-1@repomind.ai", full_name="Ret", password_hash="x")
    db_session.add(user)
    repo = Repository(
        id=str(uuid.uuid4()),
        owner_id=user.id,
        name="ret-repo",
        owner="tester",
        repository_url="https://github.com/tester/ret-repo",
        current_commit_sha="sha-active-job",
    )
    db_session.add(repo)

    # Latest completed snapshot (protected even if older)
    snap_latest = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="latest",
        object_key="k-latest",
        archive_size_bytes=1000,
        status="completed",
        completed_at=now - timedelta(days=1),
        created_at=now - timedelta(days=1),
    )
    # 20-day-old snapshot (protected: < 21 days)
    snap_20d = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="20d",
        object_key="k-20d",
        archive_size_bytes=1000,
        status="completed",
        completed_at=now - timedelta(days=20),
        created_at=now - timedelta(days=20),
    )
    # 25-day-old snapshot referenced by an active job (protected)
    snap_job = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="25d-job",
        commit_sha="sha-active-job",
        object_key="k-job",
        archive_size_bytes=1000,
        status="completed",
        completed_at=now - timedelta(days=25),
        created_at=now - timedelta(days=25),
    )
    # 22-day-old snapshot (eligible for 21-day retention)
    snap_22d = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="22d",
        object_key="k-22d",
        archive_size_bytes=1500,
        status="completed",
        completed_at=now - timedelta(days=22),
        created_at=now - timedelta(days=22),
    )
    db_session.add_all([snap_latest, snap_20d, snap_job, snap_22d])
    db_session.add(
        RepositoryIngestionJob(
            repository_id=repo.id,
            snapshot_id=snap_job.id,
            status="processing",
        )
    )
    await db_session.commit()

    eval_res = await SnapshotHistoryService.evaluate_retention(
        db_session, repo.id, now=now
    )
    eligible_ids = {s.id for s in eval_res["eligible"]}
    assert eligible_ids == {snap_22d.id}


@pytest.mark.asyncio
async def test_automatic_retention_sweep_retries_b2_and_updates_quota(
    db_session: AsyncSession,
    tmp_path,
):
    now = datetime.now(timezone.utc)
    user = User(id=str(uuid.uuid4()), email="b14-2@repomind.ai", full_name="Ret2", password_hash="x")
    db_session.add(user)
    repo = Repository(
        id=str(uuid.uuid4()),
        owner_id=user.id,
        name="ret-auto",
        owner="tester",
        repository_url="https://github.com/tester/ret-auto",
    )
    db_session.add(repo)

    snap_latest = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="latest",
        object_key=f"repomind/users/{user.id}/repos/{repo.id}/snapshots/latest.zip",
        archive_size_bytes=2_000,
        status="completed",
        completed_at=now - timedelta(days=1),
        created_at=now - timedelta(days=1),
    )
    snap_expired = RepositorySnapshot(
        id=str(uuid.uuid4()),
        repository_id=repo.id,
        owner_id=user.id,
        snapshot_tag="old",
        object_key=f"repomind/users/{user.id}/repos/{repo.id}/snapshots/old.zip",
        archive_size_bytes=3_000,
        status="completed",
        completed_at=now - timedelta(days=25),
        created_at=now - timedelta(days=25),
    )
    db_session.add_all([snap_latest, snap_expired])
    db_session.add(
        UserUsageSummary(
            user_id=user.id,
            repository_count=1,
            snapshot_count=2,
            stored_bytes=5_000,
        )
    )
    await db_session.commit()

    class FlakyMockB2:
        is_configured = True
        calls = 0
        deleted_keys = []

        def validate_object_key(self, key, expected_user_id=None, expected_repository_id=None):
            return key

        async def delete_object(self, key: str) -> bool:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Transient B2 503")
            self.deleted_keys.append(key)
            return True

    mock_b2 = FlakyMockB2()
    ws = WorkspaceService(base_storage_dir=str(tmp_path), object_storage=mock_b2)

    sweep = await SnapshotHistoryService.run_automatic_retention_sweep(
        db_session, ws, now=now
    )
    assert sweep["expired_discovered"] == 1
    assert sweep["cleanup_tasks_enqueued"] == 1
    assert sweep["snapshots_deleted_db"] == 1

    # Repository itself is never deleted
    assert await db_session.get(Repository, repo.id) is not None

    # First cleanup attempt fails transiently -> usage NOT decremented yet
    res1 = await StorageCleanupService.sweep_pending_tasks(db_session, mock_b2, now=now)
    assert res1["retried"] == 1
    summary = (
        await db_session.execute(select(UserUsageSummary).where(UserUsageSummary.user_id == user.id))
    ).scalar_one()
    assert summary.stored_bytes == 5_000

    # Second attempt after backoff succeeds -> usage decremented exactly once
    res2 = await StorageCleanupService.sweep_pending_tasks(
        db_session, mock_b2, now=now + timedelta(minutes=10)
    )
    assert res2["completed"] == 1
    assert mock_b2.deleted_keys == [snap_expired.object_key]

    await db_session.refresh(summary)
    assert summary.stored_bytes == 2_000
    assert summary.snapshot_count == 1

    # Re-running sweep does not double-decrement
    res3 = await StorageCleanupService.sweep_pending_tasks(
        db_session, mock_b2, now=now + timedelta(minutes=20)
    )
    assert res3["processed"] == 0
    await db_session.refresh(summary)
    assert summary.stored_bytes == 2_000
