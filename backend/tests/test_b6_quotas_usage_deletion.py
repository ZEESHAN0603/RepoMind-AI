import asyncio
import io
import zipfile
from typing import Dict

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.code_chunk import CodeChunk
from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_document import RepositoryDocument
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsagePeriod, UserUsageSummary
from app.services.ingestion_service import IngestionService
from app.services.storage_service import ObjectStorageService
from app.services.usage_service import QuotaUsageService
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


async def _register_and_login(client: AsyncClient, email: str, name: str) -> tuple[str, Dict[str, str]]:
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
async def test_repository_count_size_snapshot_storage_monthly_and_concurrent_quotas(
    client: AsyncClient,
    monkeypatch,
    tmp_path,
):
    """
    Verifies all 6 quota dimensions:
    1) Max repositories
    2) Max repository size
    3) Max snapshot size
    4) Max storage bytes
    5) Max monthly ingestions
    6) Concurrent quota enforcement
    """
    monkeypatch.setattr(settings, "QUOTA_MAX_REPOSITORIES", 2)
    monkeypatch.setattr(settings, "QUOTA_MAX_REPOSITORY_SIZE_BYTES", 2048)
    monkeypatch.setattr(settings, "QUOTA_MAX_SNAPSHOT_SIZE_BYTES", 1024)
    monkeypatch.setattr(settings, "QUOTA_MAX_STORAGE_BYTES", 2048)
    monkeypatch.setattr(settings, "QUOTA_MAX_MONTHLY_INGESTIONS", 3)
    monkeypatch.setattr(settings, "QUOTA_MAX_CONCURRENT_JOBS", 5)
    monkeypatch.setattr(settings, "INGESTION_INLINE_FALLBACK", False)

    user_id, headers = await _register_and_login(client, "quota_u@repomind.ai", "Quota User")

    # 1. Concurrent repo creation with a loop-local SQLite engine cannot bypass QUOTA_MAX_REPOSITORIES=2
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.db.base import Base
    from app.models.user import User

    conc_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'concurrent_quota.db'}")
    ConcSession = async_sessionmaker(bind=conc_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with conc_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with ConcSession() as s:
            s.add(User(id="conc-u1", email="conc@repomind.ai", password_hash="h", full_name="Conc"))
            await s.commit()

        async def _try_create_repo(idx: int) -> int:
            async with QuotaUsageService.get_user_lock("conc-u1"):
                async with ConcSession() as s:
                    try:
                        await QuotaUsageService.check_repository_creation_quota(s, "conc-u1")
                    except AppException as exc:
                        return exc.status_code
                    s.add(
                        Repository(
                            owner_id="conc-u1",
                            name=f"r{idx}",
                            owner="q",
                            repository_url=f"https://github.com/q/r{idx}",
                            source_type="github_public",
                            status="connected",
                        )
                    )
                    await QuotaUsageService.record_repository_created(s, "conc-u1")
                    await s.commit()
                    return 201

        c1, c2, c3 = await asyncio.gather(_try_create_repo(1), _try_create_repo(2), _try_create_repo(3))
        assert sorted([c1, c2, c3]) == [201, 201, 429]
    finally:
        await conc_engine.dispose()

    # Also create 2 repos via API and verify 3rd is rejected with QUOTA_MAX_REPOSITORIES_EXCEEDED
    r1 = await client.post("/api/v1/repositories", headers=headers, json={"repository_url": "https://github.com/q/r1"})
    r2 = await client.post("/api/v1/repositories", headers=headers, json={"repository_url": "https://github.com/q/r2"})
    r3 = await client.post("/api/v1/repositories", headers=headers, json={"repository_url": "https://github.com/q/r3"})
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "QUOTA_MAX_REPOSITORIES_EXCEEDED"
    repo_id = r1.json()["id"]

    # 2. Repository size quota enforced on ZIP upload
    big_buf = io.BytesIO()
    with zipfile.ZipFile(big_buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("big.txt", "A" * 3000)
    big_res = await client.post(
        "/api/v1/repositories/upload",
        headers=headers,
        files={"file": ("big.zip", big_buf.getvalue(), "application/zip")},
    )
    assert big_res.status_code == 413
    assert big_res.json()["error"]["code"] == "QUOTA_MAX_REPOSITORY_SIZE_EXCEEDED"

    # 3. Snapshot size quota & storage quota checks
    with pytest.raises(AppException) as snap_exc:
        QuotaUsageService.check_snapshot_size_quota(2048)
    assert snap_exc.value.code == "QUOTA_MAX_SNAPSHOT_SIZE_EXCEEDED"

    async with TestingSessionLocal() as session:
        await QuotaUsageService.record_snapshot_stored(session, user_id, 1500)
        await session.commit()
        with pytest.raises(AppException) as stor_exc:
            await QuotaUsageService.check_storage_quota(session, user_id, 1000)
        assert stor_exc.value.code == "QUOTA_MAX_STORAGE_EXCEEDED"

    # 4. Monthly ingestion quota enforced (2 ingestions already used above; 3rd succeeds, 4th fails)
    async with TestingSessionLocal() as session:
        # Mark existing jobs completed so concurrency limit isn't what triggers
        jobs = (await session.execute(select(RepositoryIngestionJob))).scalars().all()
        for j in jobs:
            j.status = "completed"
        await session.commit()

    sync_ok = await client.post(f"/api/v1/repositories/{repo_id}/sync", headers=headers)
    assert sync_ok.status_code == 200
    async with TestingSessionLocal() as session:
        jobs = (await session.execute(select(RepositoryIngestionJob))).scalars().all()
        for j in jobs:
            j.status = "completed"
        await session.commit()

    sync_blocked = await client.post(f"/api/v1/repositories/{repo_id}/sync", headers=headers)
    assert sync_blocked.status_code == 429
    assert sync_blocked.json()["error"]["code"] == "QUOTA_MAX_MONTHLY_INGESTIONS_EXCEEDED"


@pytest.mark.asyncio
async def test_usage_accounting_no_double_counting_tenant_isolation_and_reconciliation(
    client: AsyncClient,
    tmp_path,
):
    """
    Verifies:
    - Duplicate/retried ingestion does not double-count usage
    - Successful and failed ingestion outcomes are recorded accurately
    - Usage summary API is tenant-isolated
    - Reconciliation corrects drifted counters from authoritative tables
    """
    user_a_id, headers_a = await _register_and_login(client, "usage_a@repomind.ai", "Usage A")
    _, headers_b = await _register_and_login(client, "usage_b@repomind.ai", "Usage B")

    async with TestingSessionLocal() as session:
        await QuotaUsageService.get_or_create_summary(session, user_a_id)
        repo_a = Repository(
            id="usage-repo-a",
            owner_id=user_a_id,
            name="UsageRepoA",
            owner="ua",
            repository_url="https://github.com/ua/repoa",
            source_type="zip_upload",
            status="pending",
        )
        session.add(repo_a)
        await QuotaUsageService.record_repository_created(session, user_a_id)
        await session.commit()

    svc = IngestionService(workspace_service=WorkspaceService(base_storage_dir=str(tmp_path / "ws_usage")))
    zip_ok = tmp_path / "ok.zip"
    with zipfile.ZipFile(zip_ok, "w") as zf:
        zf.writestr("main.py", "print('ok')\n")

    # 1. Create job once -> duplicate create_job returns same job without double-counting
    async with TestingSessionLocal() as session:
        j1 = await svc.create_job(session, "usage-repo-a", user_id=user_a_id, zip_file_path=str(zip_ok))
        j1_dup = await svc.create_job(session, "usage-repo-a", user_id=user_a_id)
        assert j1.id == j1_dup.id
        await session.commit()

    await svc.run_pipeline("usage-repo-a", j1.id, user_a_id, zip_file_path=zip_ok)

    # 2. Failed job
    async with TestingSessionLocal() as session:
        j2 = await svc.create_job(session, "usage-repo-a", user_id=user_a_id, zip_file_path=str(tmp_path / "missing.zip"))
        await session.commit()
    await svc.run_pipeline("usage-repo-a", j2.id, user_a_id, zip_file_path=tmp_path / "missing.zip")

    # Calling outcome recorder a second time on j2 must NOT double-count
    async with TestingSessionLocal() as session:
        j2_db = await session.get(RepositoryIngestionJob, j2.id)
        await QuotaUsageService.record_ingestion_outcome(session, user_a_id, j2_db, "failed")
        await session.commit()

    # 3. Usage API shows accurate counts for A and isolated 0s for B
    res_a = await client.get("/api/v1/users/me/usage", headers=headers_a)
    assert res_a.status_code == 200
    ua = res_a.json()["usage"]
    assert ua["repository_count"] == 1
    assert ua["ingestion_operations"] == 2
    assert ua["successful_ingestions"] == 1
    assert ua["failed_ingestions"] == 1

    res_b = await client.get("/api/v1/users/me/usage", headers=headers_b)
    assert res_b.status_code == 200
    assert res_b.json()["usage"]["repository_count"] == 0
    assert res_b.json()["usage"]["ingestion_operations"] == 0

    # 4. Drift summary counters and verify reconciliation restores authoritative values
    async with TestingSessionLocal() as session:
        summary = (
            await session.execute(select(UserUsageSummary).where(UserUsageSummary.user_id == user_a_id))
        ).scalar_one()
        summary.repository_count = 99
        summary.stored_bytes = 999999
        await session.commit()

    rec_res = await client.post("/api/v1/users/me/usage/reconcile", headers=headers_a)
    assert rec_res.status_code == 200
    assert rec_res.json()["usage"]["repository_count"] == 1
    assert rec_res.json()["usage"]["stored_bytes"] == ua["stored_bytes"]
    assert rec_res.json()["usage"]["stored_bytes"] > 0


@pytest.mark.asyncio
async def test_safe_repository_deletion_ownership_b2_failure_and_idempotency(
    client: AsyncClient,
    monkeypatch,
    tmp_path,
):
    """
    Verifies:
    - Cross-tenant repository deletion is rejected (403)
    - Partial B2 cleanup failure records StorageCleanupTask(status='failed') without hiding failure
    - Cross-repo referenced B2 object key is NOT deleted
    - Second DELETE is idempotent (404)
    """
    from app.api.v1.endpoints import repositories as repo_endpoints

    user_a_id, headers_a = await _register_and_login(client, "del_a@repomind.ai", "Del A")
    _, headers_b = await _register_and_login(client, "del_b@repomind.ai", "Del B")

    b2 = ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-del-test",
        key_id="k",
        application_key="s",
        key_prefix="repomind",
    )
    deleted_calls: list[str] = []

    async def fake_delete(object_key: str) -> bool:
        deleted_calls.append(object_key)
        if "fail_snap" in object_key:
            return False
        return True

    monkeypatch.setattr(b2, "delete_object", fake_delete)
    ws = WorkspaceService(base_storage_dir=str(tmp_path / "ws_del"), object_storage=b2)
    monkeypatch.setattr(repo_endpoints, "workspace_service", ws)

    async with TestingSessionLocal() as session:
        repo_a = Repository(
            id="del-repo-a",
            owner_id=user_a_id,
            name="DelA",
            owner="da",
            repository_url="https://github.com/da/dela",
            source_type="zip_upload",
            status="completed",
        )
        repo_other = Repository(
            id="del-repo-other",
            owner_id=user_a_id,
            name="DelOther",
            owner="da",
            repository_url="https://github.com/da/delother",
            source_type="zip_upload",
            status="completed",
        )
        session.add_all([repo_a, repo_other])
        await session.flush()

        key_fail = b2.build_snapshot_key(user_a_id, "del-repo-a", "fail_snap")
        key_shared = b2.build_snapshot_key(user_a_id, "del-repo-a", "shared_snap")
        session.add_all([
            RepositorySnapshot(
                repository_id="del-repo-a",
                owner_id=user_a_id,
                snapshot_tag="fail_snap",
                object_key=key_fail,
                archive_size_bytes=500,
                status="completed",
            ),
            RepositorySnapshot(
                repository_id="del-repo-a",
                owner_id=user_a_id,
                snapshot_tag="shared_snap",
                object_key=key_shared,
                archive_size_bytes=300,
                status="completed",
            ),
            RepositorySnapshot(
                repository_id="del-repo-other",
                owner_id=user_a_id,
                snapshot_tag="shared_snap",
                object_key=key_shared,
                archive_size_bytes=300,
                status="completed",
            ),
        ])
        await session.commit()

    # User B cannot delete User A's repo
    forbidden_res = await client.delete("/api/v1/repositories/del-repo-a", headers=headers_b)
    assert forbidden_res.status_code == 403
    assert deleted_calls == []

    # User A deletes repo -> partial B2 failure recorded; shared key NOT deleted
    del_res = await client.delete("/api/v1/repositories/del-repo-a", headers=headers_a)
    assert del_res.status_code == 200
    assert "partially failed" in del_res.json()["message"].lower()
    assert key_fail in deleted_calls
    assert key_shared not in deleted_calls

    async with TestingSessionLocal() as session:
        tasks = (
            await session.execute(select(StorageCleanupTask).where(StorageCleanupTask.repository_id == "del-repo-a"))
        ).scalars().all()
        assert len(tasks) == 1
        assert tasks[0].status == "failed"
        assert tasks[0].object_key == key_fail

    # Idempotent repeat delete -> 404
    repeat_res = await client.delete("/api/v1/repositories/del-repo-a", headers=headers_a)
    assert repeat_res.status_code == 404


@pytest.mark.asyncio
async def test_safe_account_deletion_tenant_isolation_and_partial_storage_failure(
    client: AsyncClient,
    monkeypatch,
    tmp_path,
):
    """
    Deleting User A removes only User A's DB resources and B2 objects, preserves User B's
    resources untouched, and records failed B2 cleanups in StorageCleanupTask.
    """
    user_a_id, headers_a = await _register_and_login(client, "acc_a@repomind.ai", "Acc A")
    user_b_id, headers_b = await _register_and_login(client, "acc_b@repomind.ai", "Acc B")

    b2 = ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-acc-test",
        key_id="k",
        application_key="s",
        key_prefix="repomind",
    )
    deleted_keys: list[str] = []

    async def fake_delete(object_key: str) -> bool:
        deleted_keys.append(object_key)
        return "fail_acc" not in object_key

    monkeypatch.setattr(b2, "delete_object", fake_delete)
    import app.services.usage_service as usage_module
    from app.services import user_service as user_service_module

    ws = WorkspaceService(base_storage_dir=str(tmp_path / "ws_acc"), object_storage=b2)
    monkeypatch.setattr(user_service_module, "WorkspaceService", lambda: ws)

    key_a_ok = b2.build_snapshot_key(user_a_id, "acc-repo-a", "ok")
    key_a_fail = b2.build_snapshot_key(user_a_id, "acc-repo-a", "fail_acc")
    key_b = b2.build_snapshot_key(user_b_id, "acc-repo-b", "keep")

    async with TestingSessionLocal() as session:
        session.add_all([
            Repository(
                id="acc-repo-a",
                owner_id=user_a_id,
                name="AccRepoA",
                owner="aa",
                repository_url="https://github.com/aa/ra",
                source_type="zip_upload",
                status="completed",
            ),
            Repository(
                id="acc-repo-b",
                owner_id=user_b_id,
                name="AccRepoB",
                owner="ab",
                repository_url="https://github.com/ab/rb",
                source_type="zip_upload",
                status="completed",
            ),
        ])
        await session.flush()
        session.add_all([
            RepositoryFile(id="af1", repository_id="acc-repo-a", path="a.py", name="a.py", file_type="file"),
            RepositoryFile(id="bf1", repository_id="acc-repo-b", path="b.py", name="b.py", file_type="file"),
        ])
        await session.flush()
        session.add_all([
            CodeChunk(
                repository_id="acc-repo-a",
                file_id="af1",
                chunk_index=0,
                content="def a(): pass",
                start_line=1,
                end_line=1,
                token_count=4,
                embedding_json="[0.1]",
                embedding_model="m",
                dimension=1,
            ),
            CodeChunk(
                repository_id="acc-repo-b",
                file_id="bf1",
                chunk_index=0,
                content="def b(): pass",
                start_line=1,
                end_line=1,
                token_count=4,
                embedding_json="[0.1]",
                embedding_model="m",
                dimension=1,
            ),
            RepositoryDocument(
                repository_id="acc-repo-a",
                doc_type="readme",
                title="A Doc",
                content="A",
                status="approved",
                version_number=1,
            ),
            RepositoryDocument(
                repository_id="acc-repo-b",
                doc_type="readme",
                title="B Doc",
                content="B",
                status="approved",
                version_number=1,
            ),
            RepositorySnapshot(
                repository_id="acc-repo-a",
                owner_id=user_a_id,
                snapshot_tag="ok",
                object_key=key_a_ok,
                archive_size_bytes=10,
                status="completed",
            ),
            RepositorySnapshot(
                repository_id="acc-repo-a",
                owner_id=user_a_id,
                snapshot_tag="fail_acc",
                object_key=key_a_fail,
                archive_size_bytes=10,
                status="completed",
            ),
            RepositorySnapshot(
                repository_id="acc-repo-b",
                owner_id=user_b_id,
                snapshot_tag="keep",
                object_key=key_b,
                archive_size_bytes=10,
                status="completed",
            ),
        ])
        await session.commit()

    del_res = await client.delete("/api/v1/users/me", headers=headers_a)
    assert del_res.status_code == 200
    assert "partially failed" in del_res.json()["message"].lower()
    assert set(deleted_keys) == {key_a_ok, key_a_fail}
    assert key_b not in deleted_keys

    # Verify User B's resources are completely untouched and failed cleanup task is audited
    async with TestingSessionLocal() as session:
        assert await session.get(Repository, "acc-repo-a") is None
        assert await session.get(Repository, "acc-repo-b") is not None
        b_chunks = (
            await session.execute(select(CodeChunk).where(CodeChunk.repository_id == "acc-repo-b"))
        ).scalars().all()
        assert len(b_chunks) == 1

        tasks = (
            await session.execute(select(StorageCleanupTask).where(StorageCleanupTask.user_id == user_a_id))
        ).scalars().all()
        statuses_by_key = {t.object_key: t.status for t in tasks}
        assert statuses_by_key[key_a_ok] == "completed"
        assert statuses_by_key[key_a_fail] == "failed"

    # User B can still query their own usage
    b_usage = await client.get("/api/v1/users/me/usage", headers=headers_b)
    assert b_usage.status_code == 200
