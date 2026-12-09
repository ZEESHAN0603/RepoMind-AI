import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsageSummary
from app.services.github_service import GitHubService
from app.services.ingestion_service import IngestionService
from app.services.snapshot_history_service import SnapshotHistoryService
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
async def test_snapshot_history_ordering_isolation_metadata_zip_and_selection(
    client: AsyncClient,
):
    """
    Covers:
    1) Snapshot history ordering (newest first)
    2) Ownership and tenant isolation (403 for other user)
    3) GitHub commit metadata preservation
    4) ZIP snapshots without commit metadata
    5) Historical snapshot selection without overwriting latest snapshot
    """
    user_a, headers_a = await _register_and_login(client, "b7_a@repomind.ai", "B7 A")
    _, headers_b = await _register_and_login(client, "b7_b@repomind.ai", "B7 B")

    t_old = datetime.now(timezone.utc) - timedelta(days=5)
    t_mid = datetime.now(timezone.utc) - timedelta(days=2)
    t_new = datetime.now(timezone.utc) - timedelta(hours=1)

    async with TestingSessionLocal() as session:
        repo_a = Repository(
            id="b7-repo-a",
            owner_id=user_a,
            name="B7Repo",
            owner="b7a",
            repository_url="https://github.com/b7a/repo",
            source_type="github_public",
            current_commit_sha="sha3333",
            status="completed",
        )
        session.add(repo_a)
        await session.flush()

        s_old = RepositorySnapshot(
            id="snap-old",
            repository_id="b7-repo-a",
            owner_id=user_a,
            commit_sha="sha1111",
            commit_message="initial commit",
            commit_author="Alice",
            commit_timestamp=t_old,
            snapshot_tag="commit:sha1111",
            object_key="repomind/snapshots/u/r/sha1111.zip",
            archive_size_bytes=100,
            status="completed",
            completed_at=t_old,
            created_at=t_old,
        )
        s_zip = RepositorySnapshot(
            id="snap-zip",
            repository_id="b7-repo-a",
            owner_id=user_a,
            commit_sha=None,
            snapshot_tag="baseline",
            object_key="repomind/snapshots/u/r/baseline.zip",
            archive_size_bytes=120,
            status="completed",
            completed_at=t_mid,
            created_at=t_mid,
        )
        s_new = RepositorySnapshot(
            id="snap-new",
            repository_id="b7-repo-a",
            owner_id=user_a,
            commit_sha="sha3333",
            commit_message="latest feature",
            commit_author="Bob",
            commit_timestamp=t_new,
            snapshot_tag="commit:sha3333",
            object_key="repomind/snapshots/u/r/sha3333.zip",
            archive_size_bytes=150,
            status="completed",
            completed_at=t_new,
            created_at=t_new,
        )
        session.add_all([s_old, s_zip, s_new])
        await session.commit()

    # Tenant isolation: User B gets 403 on list, detail, select, prune
    assert (await client.get("/api/v1/repositories/b7-repo-a/snapshots", headers=headers_b)).status_code == 403
    assert (await client.get("/api/v1/repositories/b7-repo-a/snapshots/snap-old", headers=headers_b)).status_code == 403
    assert (await client.post("/api/v1/repositories/b7-repo-a/snapshots/snap-old/select", headers=headers_b)).status_code == 403
    assert (await client.post("/api/v1/repositories/b7-repo-a/snapshots/prune", headers=headers_b)).status_code == 403

    # Ordered newest first with commit & ZIP metadata
    list_res = await client.get("/api/v1/repositories/b7-repo-a/snapshots", headers=headers_a)
    assert list_res.status_code == 200
    items = list_res.json()
    assert [i["id"] for i in items] == ["snap-new", "snap-zip", "snap-old"]
    assert items[0]["is_latest"] is True
    assert items[0]["commit_message"] == "latest feature"
    assert items[0]["commit_author"] == "Bob"
    assert items[1]["commit_sha"] is None

    # Selecting historical snapshot sets active context without overwriting latest
    sel_res = await client.post("/api/v1/repositories/b7-repo-a/snapshots/snap-old/select", headers=headers_a)
    assert sel_res.status_code == 200
    assert sel_res.json()["is_active"] is True
    assert sel_res.json()["is_latest"] is False

    list_after = (await client.get("/api/v1/repositories/b7-repo-a/snapshots", headers=headers_a)).json()
    by_id = {x["id"]: x for x in list_after}
    assert by_id["snap-old"]["is_active"] is True
    assert by_id["snap-new"]["is_latest"] is True


@pytest.mark.asyncio
async def test_snapshot_retention_protections_shared_b2_failure_recovery_and_usage_consistency(
    monkeypatch, tmp_path
):
    """
    Covers:
    6) Latest successful snapshot protection
    7) Count retention limit
    8) Age-based retention & dry-run
    9) Active-job snapshot protection
    10) Shared B2 object protection
    11) Cleanup task creation & idempotency
    12) B2 deletion failure & recovery
    13) B6 usage summary consistency after deletion
    """
    monkeypatch.setattr(settings, "SNAPSHOT_RETENTION_ENABLED", True)
    monkeypatch.setattr(settings, "SNAPSHOT_RETENTION_MAX_COUNT", 2)
    monkeypatch.setattr(settings, "SNAPSHOT_RETENTION_MAX_AGE_DAYS", 30)

    b2 = ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-b7-ret",
        key_id="k",
        application_key="s",
        key_prefix="repomind",
    )
    delete_calls: List[str] = []
    fail_mode = {"fail": True}

    async def fake_delete(object_key: str) -> bool:
        delete_calls.append(object_key)
        return not fail_mode["fail"]

    monkeypatch.setattr(b2, "delete_object", fake_delete)
    ws = WorkspaceService(base_storage_dir=str(tmp_path / "ws_ret"), object_storage=b2)

    now = datetime.now(timezone.utc)
    from app.models.user import User

    async with TestingSessionLocal() as session:
        session.add(User(id="ret-u1", email="ret@repomind.ai", password_hash="h", full_name="Ret"))
        await session.flush()
        session.add_all([
            Repository(id="ret-r1", owner_id="ret-u1", name="R1", owner="ret", repository_url="https://github.com/r/1", status="completed"),
            Repository(id="ret-r2", owner_id="ret-u1", name="R2", owner="ret", repository_url="https://github.com/r/2", status="completed"),
        ])
        await session.flush()

        # 5 snapshots on ret-r1:
        # s1: latest (protected)
        # s2: second newest (within max_count=2, age=10d < 30d)
        # s3: 40d old, referenced by active job (protected)
        # s4: 50d old, shared B2 key with ret-r2 (eligible for DB prune, B2 key protected!)
        # s5: 60d old, unshared B2 key (eligible for prune + B2 deletion)
        s1 = RepositorySnapshot(id="s1", repository_id="ret-r1", owner_id="ret-u1", snapshot_tag="s1", object_key="repomind/snapshots/ret-u1/ret-r1/s1.zip", archive_size_bytes=100, status="completed", completed_at=now - timedelta(days=1), created_at=now - timedelta(days=1))
        s2 = RepositorySnapshot(id="s2", repository_id="ret-r1", owner_id="ret-u1", snapshot_tag="s2", object_key="repomind/snapshots/ret-u1/ret-r1/s2.zip", archive_size_bytes=100, status="completed", completed_at=now - timedelta(days=10), created_at=now - timedelta(days=10))
        s3 = RepositorySnapshot(id="s3", repository_id="ret-r1", owner_id="ret-u1", snapshot_tag="s3", object_key="repomind/snapshots/ret-u1/ret-r1/s3.zip", archive_size_bytes=100, status="completed", completed_at=now - timedelta(days=40), created_at=now - timedelta(days=40))
        s4 = RepositorySnapshot(id="s4", repository_id="ret-r1", owner_id="ret-u1", snapshot_tag="s4", object_key="repomind/snapshots/ret-u1/ret-r1/shared.zip", archive_size_bytes=200, status="completed", completed_at=now - timedelta(days=50), created_at=now - timedelta(days=50))
        s5 = RepositorySnapshot(id="s5", repository_id="ret-r1", owner_id="ret-u1", snapshot_tag="s5", object_key="repomind/snapshots/ret-u1/ret-r1/s5.zip", archive_size_bytes=300, status="completed", completed_at=now - timedelta(days=60), created_at=now - timedelta(days=60))
        s_other = RepositorySnapshot(id="s-other", repository_id="ret-r2", owner_id="ret-u1", snapshot_tag="so", object_key="repomind/snapshots/ret-u1/ret-r1/shared.zip", archive_size_bytes=200, status="completed", completed_at=now, created_at=now)
        session.add_all([s1, s2, s3, s4, s5, s_other])
        session.add(RepositoryIngestionJob(id="j-act", repository_id="ret-r1", snapshot_id="s3", status="processing"))
        await QuotaUsageService.reconcile_user_usage(session, "ret-u1")
        await session.commit()

    # 1. Dry-run reports eligible (s4, s5) without deleting anything
    async with TestingSessionLocal() as session:
        dry = await SnapshotHistoryService.prune_snapshots(session, "ret-u1", "ret-r1", ws, dry_run=True, now=now)
        assert dry["dry_run"] is True
        assert set(dry["eligible_snapshot_ids"]) == {"s4", "s5"}
        assert {"s1", "s2", "s3"}.issubset(set(dry["protected_snapshot_ids"]))
        assert delete_calls == []

    # 2. First execute with B2 delete failing on s5 -> s4 deleted (shared B2 key skipped), s5 kept & cleanup task failed, usage consistent
    async with TestingSessionLocal() as session:
        res1 = await SnapshotHistoryService.prune_snapshots(session, "ret-u1", "ret-r1", ws, dry_run=False, now=now)
        assert res1["deleted_snapshot_ids"] == ["s4"]
        assert res1["failed_snapshot_ids"] == ["s5"]
        assert "repomind/snapshots/ret-u1/ret-r1/shared.zip" not in delete_calls
        assert "repomind/snapshots/ret-u1/ret-r1/s5.zip" in delete_calls

        summary1 = (await session.execute(select(UserUsageSummary).where(UserUsageSummary.user_id == "ret-u1"))).scalar_one()
        assert summary1.snapshot_count == 5  # 6 - 1 (s4 deleted, s5 preserved)
        assert summary1.stored_bytes == 800  # 1000 - 200 (s4)

        task_s5 = (await session.execute(select(StorageCleanupTask).where(StorageCleanupTask.object_key == "repomind/snapshots/ret-u1/ret-r1/s5.zip"))).scalar_one()
        assert task_s5.status == "failed"

    # 3. Recovery run after B2 recovers -> s5 deleted, cleanup task completed, usage decremented by 300
    fail_mode["fail"] = False
    async with TestingSessionLocal() as session:
        res2 = await SnapshotHistoryService.prune_snapshots(session, "ret-u1", "ret-r1", ws, dry_run=False, now=now)
        assert res2["deleted_snapshot_ids"] == ["s5"]
        assert res2["failed_count"] == 0
        summary2 = (await session.execute(select(UserUsageSummary).where(UserUsageSummary.user_id == "ret-u1"))).scalar_one()
        assert summary2.snapshot_count == 4
        assert summary2.stored_bytes == 500

        task_s5_after = (await session.execute(select(StorageCleanupTask).where(StorageCleanupTask.object_key == "repomind/snapshots/ret-u1/ret-r1/s5.zip"))).scalar_one()
        assert task_s5_after.status == "completed"

    # 4. Idempotent rerun -> 0 eligible
    async with TestingSessionLocal() as session:
        res3 = await SnapshotHistoryService.prune_snapshots(session, "ret-u1", "ret-r1", ws, dry_run=False, now=now)
        assert res3["eligible_count"] == 0
        assert res3["deleted_count"] == 0


@pytest.mark.asyncio
async def test_incremental_updates_unchanged_changed_added_deleted_fallback_and_failure_safety(
    monkeypatch, tmp_path
):
    """
    Covers:
    14) Incremental update with unchanged files preserves existing file/symbol/chunk records
    15) Incremental update with changed & added files reprocesses only changed/added
    16) Incremental update with deleted files removes stale records
    17) Safe full-ingestion fallback when hashes are missing/corrupt
    18) Failed incremental update preserves previous successful snapshot
    """
    from app.models.user import User

    ws = WorkspaceService(base_storage_dir=str(tmp_path / "ws_inc"))
    svc = IngestionService(workspace_service=ws)

    async with TestingSessionLocal() as session:
        session.add(User(id="inc-u1", email="inc@repomind.ai", password_hash="h", full_name="Inc"))
        await session.flush()
        session.add(
            Repository(
                id="inc-r1",
                owner_id="inc-u1",
                name="inc-repo",
                owner="inc",
                repository_url="https://github.com/inc/repo",
                source_type="github_public",
                default_branch="main",
                status="pending",
            )
        )
        await session.flush()
        j1 = RepositoryIngestionJob(id="inc-j1", repository_id="inc-r1", user_id="inc-u1", status="pending")
        session.add(j1)
        await session.commit()

    repo_files_state = {
        "repo-main/keep.py": "def keep_fn():\n    return 1\n",
        "repo-main/change.py": "def change_fn():\n    return 'v1'\n",
        "repo-main/delete_me.py": "def gone_fn():\n    return 0\n",
    }
    commit_state = {"sha": "commit_v1"}

    async def mock_get_sha(owner, repo, branch, access_token=None):
        return commit_state["sha"]

    async def mock_get_commit_details(owner, repo, commit_sha, access_token=None):
        return {
            "sha": commit_sha,
            "message": f"msg for {commit_sha}",
            "author_name": "Dev",
            "commit_timestamp": "2026-12-09T00:00:00Z",
        }

    async def mock_download_archive(owner, repo, branch, destination_zip_path, access_token=None):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for p, content in repo_files_state.items():
                zf.writestr(p, content)
        Path(destination_zip_path).parent.mkdir(parents=True, exist_ok=True)
        Path(destination_zip_path).write_bytes(buf.getvalue())
        return destination_zip_path

    monkeypatch.setattr(GitHubService, "get_latest_commit_sha", mock_get_sha)
    monkeypatch.setattr(GitHubService, "get_commit_details", mock_get_commit_details)
    monkeypatch.setattr(GitHubService, "download_archive", mock_download_archive)

    # 1. Initial full ingestion (v1)
    await svc.run_pipeline("inc-r1", "inc-j1", "inc-u1")

    async with TestingSessionLocal() as session:
        keep_file_v1 = (await session.execute(select(RepositoryFile).where(RepositoryFile.repository_id == "inc-r1", RepositoryFile.path == "keep.py"))).scalar_one()
        keep_sym_v1 = (await session.execute(select(CodeSymbol).where(CodeSymbol.file_id == keep_file_v1.id))).scalar_one()
        keep_file_id_v1 = keep_file_v1.id
        keep_sym_id_v1 = keep_sym_v1.id
        snap_v1 = (await session.execute(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == "inc-r1", RepositorySnapshot.commit_sha == "commit_v1"))).scalar_one()
        assert snap_v1.commit_message == "msg for commit_v1"

    # 2. Incremental update with unchanged files -> preserves IDs
    async with TestingSessionLocal() as session:
        j2 = RepositoryIngestionJob(id="inc-j2", repository_id="inc-r1", user_id="inc-u1", status="pending")
        session.add(j2)
        await session.commit()
    await svc.run_pipeline("inc-r1", "inc-j2", "inc-u1")

    async with TestingSessionLocal() as session:
        keep_file_v2 = (await session.execute(select(RepositoryFile).where(RepositoryFile.repository_id == "inc-r1", RepositoryFile.path == "keep.py"))).scalar_one()
        keep_sym_v2 = (await session.execute(select(CodeSymbol).where(CodeSymbol.file_id == keep_file_v2.id))).scalar_one()
        assert keep_file_v2.id == keep_file_id_v1
        assert keep_sym_v2.id == keep_sym_id_v1

    # 3. Incremental update with changed, added, and deleted files
    commit_state["sha"] = "commit_v2"
    repo_files_state["repo-main/change.py"] = "def change_fn_v2():\n    return 'v2'\n"
    repo_files_state["repo-main/added.py"] = "def added_fn():\n    return 99\n"
    repo_files_state.pop("repo-main/delete_me.py")

    async with TestingSessionLocal() as session:
        j3 = RepositoryIngestionJob(id="inc-j3", repository_id="inc-r1", user_id="inc-u1", status="pending")
        session.add(j3)
        await session.commit()
    await svc.run_pipeline("inc-r1", "inc-j3", "inc-u1")

    async with TestingSessionLocal() as session:
        # Unchanged file & symbol preserved
        keep_file_v3 = (await session.execute(select(RepositoryFile).where(RepositoryFile.repository_id == "inc-r1", RepositoryFile.path == "keep.py"))).scalar_one()
        assert keep_file_v3.id == keep_file_id_v1

        # Deleted file & its symbols removed
        del_file = (await session.execute(select(RepositoryFile).where(RepositoryFile.repository_id == "inc-r1", RepositoryFile.path == "delete_me.py"))).scalar_one_or_none()
        assert del_file is None
        gone_sym = (await session.execute(select(CodeSymbol).where(CodeSymbol.repository_id == "inc-r1", CodeSymbol.name == "gone_fn"))).scalar_one_or_none()
        assert gone_sym is None

        # Changed & added symbols present
        sym_names = {s.name for s in (await session.execute(select(CodeSymbol).where(CodeSymbol.repository_id == "inc-r1"))).scalars().all()}
        assert {"keep_fn", "change_fn_v2", "added_fn"}.issubset(sym_names)

    # 4. Failed incremental update preserves previous completed snapshot (commit_v2)
    commit_state["sha"] = "commit_v3_fail"
    repo_files_state["repo-main/added.py"] = "def added_fn_broken():\n    return 0\n"
    from app.repositories.file_repository import FileRepository

    async def crash_mid_update(*args, **kwargs):
        raise RuntimeError("Simulated mid-incremental failure")

    monkeypatch.setattr(FileRepository, "save_files_batch", crash_mid_update)
    async with TestingSessionLocal() as session:
        j4 = RepositoryIngestionJob(id="inc-j4", repository_id="inc-r1", user_id="inc-u1", status="pending")
        session.add(j4)
        await session.commit()
    await svc.run_pipeline("inc-r1", "inc-j4", "inc-u1")

    async with TestingSessionLocal() as session:
        snap_v2 = (await session.execute(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == "inc-r1", RepositorySnapshot.commit_sha == "commit_v2"))).scalar_one()
        assert snap_v2.status == "completed"
        snap_v3 = (await session.execute(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == "inc-r1", RepositorySnapshot.commit_sha == "commit_v3_fail", RepositorySnapshot.status == "completed"))).scalar_one_or_none()
        assert snap_v3 is None

    # 5. Safe full-ingestion fallback when file_hashes_json is missing/corrupt
    monkeypatch.undo()
    monkeypatch.setattr(GitHubService, "get_latest_commit_sha", mock_get_sha)
    monkeypatch.setattr(GitHubService, "get_commit_details", mock_get_commit_details)
    monkeypatch.setattr(GitHubService, "download_archive", mock_download_archive)
    commit_state["sha"] = "commit_v4"

    async with TestingSessionLocal() as session:
        latest_snap = (await session.execute(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == "inc-r1", RepositorySnapshot.status == "completed").order_by(RepositorySnapshot.created_at.desc()).limit(1))).scalar_one()
        latest_snap.file_hashes_json = "{corrupt-json"
        j5 = RepositoryIngestionJob(id="inc-j5", repository_id="inc-r1", user_id="inc-u1", status="pending")
        session.add(j5)
        await session.commit()

    await svc.run_pipeline("inc-r1", "inc-j5", "inc-u1")
    async with TestingSessionLocal() as session:
        j5_db = await session.get(RepositoryIngestionJob, "inc-j5")
        assert j5_db is not None and j5_db.status == "completed"
        keep_file_v4 = (await session.execute(select(RepositoryFile).where(RepositoryFile.repository_id == "inc-r1", RepositoryFile.path == "keep.py"))).scalar_one()
        assert keep_file_v4.id != keep_file_id_v1  # Full ingestion replaced file rows cleanly
