import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict
import zipfile

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.exceptions import ConflictException
from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.models.user import User
from app.repositories.ingestion_job_repository import IngestionJobRepository
from app.services.ingestion_service import IngestionService
from app.services.storage_service import ObjectStorageService
from app.services.workspace_service import WorkspaceService
from app.worker import IngestionWorker
from tests.conftest import TestingSessionLocal


async def _seed_user_and_repo(suffix: str) -> tuple[str, str]:
    async with TestingSessionLocal() as session:
        user = User(
            id=f"b5-user-{suffix}",
            email=f"b5_{suffix}@repomind.ai",
            full_name=f"B5 User {suffix}",
            password_hash="hashed-pw",
        )
        session.add(user)
        await session.flush()

        repo = Repository(
            id=f"b5-repo-{suffix}",
            owner_id=user.id,
            name=f"repo-{suffix}",
            owner="b5tester",
            repository_url=f"https://github.com/b5tester/repo-{suffix}",
            source_type="zip_upload",
            status="pending",
        )
        session.add(repo)
        await session.commit()
        return user.id, repo.id


@pytest.mark.asyncio
async def test_durable_job_persistence_active_processing_and_duplicate_rejection():
    """
    Verifies:
    - Durable job persistence with 'pending' status
    - 'processing' and 'retry_wait' are included in active-job detection
    - Duplicate active jobs are rejected by create_job(raise_on_duplicate=True) and DB partial unique index
    """
    user_id, repo_id = await _seed_user_and_repo("dup")
    svc = IngestionService()

    async with TestingSessionLocal() as session:
        job = await svc.create_job(
            session,
            repo_id,
            "Pending upload",
            user_id=user_id,
            operation_type="ingest",
        )
        await session.commit()
        assert job.status == "pending"
        assert job.user_id == user_id
        assert job.operation_type == "ingest"

        # Duplicate check while pending
        with pytest.raises(ConflictException):
            await svc.create_job(session, repo_id, user_id=user_id, operation_type="ingest", raise_on_duplicate=True)

        # Transition to 'processing' -> still detected as active!
        job.status = "processing"
        await session.commit()
        active = await IngestionJobRepository(session).get_active_for_repository(repo_id, "ingest")
        assert active is not None and active.id == job.id
        with pytest.raises(ConflictException):
            await svc.create_job(session, repo_id, user_id=user_id, operation_type="ingest", raise_on_duplicate=True)

        # Transition to 'retry_wait' -> still detected as active!
        job.status = "retry_wait"
        await session.commit()
        active_rw = await IngestionJobRepository(session).get_active_for_repository(repo_id, "ingest")
        assert active_rw is not None and active_rw.id == job.id

        # Database-level partial unique index prevents second active row directly
        session.add(
            RepositoryIngestionJob(
                repository_id=repo_id,
                operation_type="ingest",
                status="pending",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_concurrent_job_claim_prevents_double_processing():
    """Two concurrent workers claiming from the queue must result in exactly one winner."""
    user_id, repo_id = await _seed_user_and_repo("claim")
    async with TestingSessionLocal() as session:
        job = RepositoryIngestionJob(
            repository_id=repo_id,
            user_id=user_id,
            operation_type="ingest",
            status="pending",
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    async def _claim(worker_name: str):
        async with TestingSessionLocal() as s:
            return await IngestionJobRepository(s).claim_next_pending_job(worker_name)

    res_a, res_b = await asyncio.gather(_claim("worker-a"), _claim("worker-b"))
    claimed = [r for r in (res_a, res_b) if r is not None]
    assert len(claimed) == 1
    assert claimed[0].id == job_id
    assert claimed[0].status == "processing"
    assert claimed[0].worker_id in ("worker-a", "worker-b")


@pytest.mark.asyncio
async def test_worker_pickup_after_restart_and_successful_completion(tmp_path, monkeypatch):
    """
    With INGESTION_INLINE_FALLBACK=False, a persisted pending job is picked up by
    a fresh IngestionWorker (simulating restart) and completes cleanly.
    """
    monkeypatch.setattr(settings, "INGESTION_INLINE_FALLBACK", False)
    user_id, repo_id = await _seed_user_and_repo("pickup")

    zip_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("app.py", "def hello():\n    return 'world'\n")

    svc = IngestionService(workspace_service=WorkspaceService(base_storage_dir=str(tmp_path / "ws")))
    async with TestingSessionLocal() as session:
        job = await svc.create_job(
            session,
            repo_id,
            "Pending extraction",
            user_id=user_id,
            zip_file_path=str(zip_path),
        )
        await session.commit()
        job_id = job.id

    worker = IngestionWorker(worker_id="worker-restart-1", ingestion_service=svc)
    claimed_id = await worker.run_once()
    assert claimed_id == job_id
    assert worker.processed_count == 1
    assert worker.active_job_id is None

    async with TestingSessionLocal() as session:
        db_job = await session.get(RepositoryIngestionJob, job_id)
        db_repo = await session.get(Repository, repo_id)
        assert db_job is not None and db_job.status == "completed"
        assert db_job.progress_percent == 100
        assert db_job.completed_at is not None
        assert db_repo is not None and db_repo.status == "completed"


@pytest.mark.asyncio
async def test_worker_retry_backoff_and_permanent_failure(tmp_path, monkeypatch):
    """Worker retries failed jobs with exponential backoff up to max_retries, then marks permanent failure."""
    monkeypatch.setattr(settings, "INGESTION_RETRY_BASE_DELAY_SECONDS", 10.0)
    monkeypatch.setattr(settings, "INGESTION_RETRY_MAX_DELAY_SECONDS", 60.0)

    user_id, repo_id = await _seed_user_and_repo("retry")
    missing_zip = tmp_path / "does_not_exist.zip"
    svc = IngestionService(workspace_service=WorkspaceService(base_storage_dir=str(tmp_path / "ws_retry")))

    async with TestingSessionLocal() as session:
        job = RepositoryIngestionJob(
            repository_id=repo_id,
            user_id=user_id,
            operation_type="ingest",
            zip_file_path=str(missing_zip),
            status="pending",
            max_retries=2,
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    worker = IngestionWorker(worker_id="worker-retry", ingestion_service=svc)

    # Attempt 1 -> retry_wait (retry_count=1, next_retry_at in future)
    await worker.run_once()
    async with TestingSessionLocal() as session:
        j1 = await session.get(RepositoryIngestionJob, job_id)
        assert j1 is not None and j1.status == "retry_wait"
        assert j1.retry_count == 1
        assert j1.next_retry_at is not None
        # Not eligible before next_retry_at
        assert await IngestionJobRepository(session).claim_next_pending_job("worker-retry") is None
        # Advance clock past next_retry_at
        j1.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()

    # Attempt 2 -> retry_wait (retry_count=2)
    await worker.run_once()
    async with TestingSessionLocal() as session:
        j2 = await session.get(RepositoryIngestionJob, job_id)
        assert j2 is not None and j2.status == "retry_wait"
        assert j2.retry_count == 2
        j2.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()

    # Attempt 3 (exceeds max_retries=2) -> permanent 'failed'
    await worker.run_once()
    async with TestingSessionLocal() as session:
        j3 = await session.get(RepositoryIngestionJob, job_id)
        r3 = await session.get(Repository, repo_id)
        assert j3 is not None and j3.status == "failed"
        assert j3.completed_at is not None
        assert r3 is not None and r3.status == "failed"


@pytest.mark.asyncio
async def test_interrupted_job_recovery_and_graceful_shutdown_never_fail_completed():
    """
    Verifies:
    - Interrupted in-flight jobs are recovered to 'pending' when retries remain
    - Interrupted jobs exceeding max_retries are marked 'failed'
    - Completed jobs are NEVER marked failed
    - Graceful shutdown releases in-flight jobs back to 'pending'
    """
    user_id, repo_id = await _seed_user_and_repo("recover")
    _, repo_done_id = await _seed_user_and_repo("done")
    _, repo_exhausted_id = await _seed_user_and_repo("exh")

    stale_time = datetime.now(timezone.utc) - timedelta(minutes=20)
    async with TestingSessionLocal() as session:
        j_stale = RepositoryIngestionJob(
            id="job-stale-1",
            repository_id=repo_id,
            user_id=user_id,
            status="processing",
            retry_count=0,
            max_retries=3,
            worker_id="dead-worker",
            heartbeat_at=stale_time,
        )
        j_done = RepositoryIngestionJob(
            id="job-done-1",
            repository_id=repo_done_id,
            user_id=f"b5-user-done",
            status="completed",
            progress_percent=100,
            completed_at=stale_time,
        )
        j_exh = RepositoryIngestionJob(
            id="job-exh-1",
            repository_id=repo_exhausted_id,
            user_id=f"b5-user-exh",
            status="analyzing",
            retry_count=3,
            max_retries=3,
            worker_id="dead-worker",
            heartbeat_at=stale_time,
        )
        session.add_all([j_stale, j_done, j_exh])
        await session.commit()

    async with TestingSessionLocal() as session:
        stats = await IngestionJobRepository(session).recover_interrupted_jobs(stale_after_seconds=300)
        assert stats == {"requeued": 1, "failed": 1}

    async with TestingSessionLocal() as session:
        assert (await session.get(RepositoryIngestionJob, "job-stale-1")).status == "pending"
        assert (await session.get(RepositoryIngestionJob, "job-exh-1")).status == "failed"
        done_job = await session.get(RepositoryIngestionJob, "job-done-1")
        assert done_job.status == "completed"  # Never touched

        # Simulate graceful shutdown releasing an active job back to pending
        claimed = await IngestionJobRepository(session).claim_next_pending_job("graceful-w1")
        assert claimed is not None and claimed.id == "job-stale-1"
        released = await IngestionJobRepository(session).release_job_on_shutdown("job-stale-1", "graceful-w1")
        assert released is True
        re_check = await session.get(RepositoryIngestionJob, "job-stale-1")
        assert re_check.status == "pending"
        assert re_check.worker_id is None


@pytest.mark.asyncio
async def test_failure_between_b2_upload_and_commit_reconciles_orphan_without_deleting_valid_snapshots(
    tmp_path, monkeypatch
):
    """
    If ingestion uploads a new snapshot to B2 and then fails before final commit:
    - The uncommitted B2 object uploaded during the failed run is deleted (no orphan left)
    - Any pre-existing valid 'completed' snapshot is NEVER deleted
    """
    user_id, repo_id = await _seed_user_and_repo("orphan")
    b2 = ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-b5-test",
        key_id="k1",
        application_key="s1",
        key_prefix="repomind",
    )
    bucket: Dict[str, bytes] = {}
    valid_key = b2.build_snapshot_key(user_id, repo_id, "valid_old")
    bucket[valid_key] = b"valid-existing-snapshot"

    async def fake_upload(object_key: str, data: bytes, content_type: str = "application/zip") -> bool:
        bucket[object_key] = data
        return True

    async def fake_head(object_key: str):
        if object_key not in bucket:
            return None
        return {"key": object_key, "content_length": len(bucket[object_key]), "etag": "e1"}

    async def fake_download(object_key: str, expected_sha256: str | None = None):
        return bucket.get(object_key)

    async def fake_delete(object_key: str) -> bool:
        bucket.pop(object_key, None)
        return True

    monkeypatch.setattr(b2, "upload_bytes", fake_upload)
    monkeypatch.setattr(b2, "head_object", fake_head)
    monkeypatch.setattr(b2, "download_bytes", fake_download)
    monkeypatch.setattr(b2, "delete_object", fake_delete)

    ws = WorkspaceService(base_storage_dir=str(tmp_path / "ws_orphan"), object_storage=b2)
    svc = IngestionService(workspace_service=ws)

    # Seed pre-existing valid completed snapshot + pending job
    async with TestingSessionLocal() as session:
        session.add(
            RepositorySnapshot(
                repository_id=repo_id,
                owner_id=user_id,
                snapshot_tag="valid_old",
                storage_provider="backblaze_b2",
                bucket_name=b2.bucket_name,
                object_key=valid_key,
                checksum_sha256="abc",
                archive_size_bytes=len(bucket[valid_key]),
                source_size_bytes=100,
                file_count=1,
                excluded_file_count=0,
                status="completed",
            )
        )
        job = RepositoryIngestionJob(
            id="job-orphan-1",
            repository_id=repo_id,
            user_id=user_id,
            status="pending",
        )
        session.add(job)
        await session.commit()

    # Cause UpdateRepository.list_versions_by_repo to crash AFTER B2 upload and BEFORE DB commit
    from app.repositories.update_repository import UpdateRepository

    async def crash_after_b2(*args, **kwargs):
        raise RuntimeError("Simulated crash between B2 upload and DB commit")

    monkeypatch.setattr(UpdateRepository, "list_versions_by_repo", crash_after_b2)

    zip_path = tmp_path / "orphan.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("main.py", "print('new')\n")

    await svc.run_pipeline(
        repository_id=repo_id,
        job_id="job-orphan-1",
        user_id=user_id,
        zip_file_path=zip_path,
    )

    new_orphan_key = b2.build_snapshot_key(user_id, repo_id, "baseline")
    assert new_orphan_key not in bucket  # Uncommitted orphan cleaned up
    assert valid_key in bucket  # Pre-existing valid snapshot NEVER deleted


@pytest.mark.asyncio
async def test_worker_queue_health_endpoint(client: AsyncClient, monkeypatch):
    """Verifies /health/worker exposes durable queue visibility when authorized with ops token."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", "test-ops-token-32-chars-minimum-123456")
    res = await client.get(
        "/health/worker",
        headers={"Authorization": "Bearer test-ops-token-32-chars-minimum-123456"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "healthy"
    assert "queue" in data
    for key in ("pending", "processing", "retry_wait", "completed", "failed"):
        assert key in data["queue"]
