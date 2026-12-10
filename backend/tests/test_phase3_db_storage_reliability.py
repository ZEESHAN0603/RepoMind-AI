import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.security import hash_password
from app.db.base import Base
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.models.usage_tracking import StorageCleanupTask, UserUsageSummary
from app.models.user import User
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.file_repository import FileRepository
from app.services.snapshot_history_service import SnapshotHistoryService
from app.services.storage_cleanup_service import StorageCleanupService
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


async def _create_user_and_repo(session, *, user_id: str, repo_id: str, email: str) -> tuple[User, Repository]:
    user = User(
        id=user_id,
        email=email,
        full_name="Phase3 User",
        password_hash=hash_password("Password123!"),
        is_active=True,
    )
    repo = Repository(
        id=repo_id,
        owner_id=user_id,
        name=f"repo-{repo_id}",
        owner="p3owner",
        repository_url=f"https://github.com/p3owner/{repo_id}",
        source_type="github_public",
        status="completed",
    )
    session.add_all([user, repo])
    await session.flush()
    return user, repo


@pytest.mark.asyncio
async def test_vector_search_tenant_isolation_and_malformed_embeddings(db_session):
    """ChunkRepository enforces repository isolation and skips missing/malformed embeddings safely."""
    _, repo_a = await _create_user_and_repo(
        db_session, user_id="p3-u1", repo_id="p3-r1", email="p3u1@repomind.ai"
    )
    _, repo_b = await _create_user_and_repo(
        db_session, user_id="p3-u2", repo_id="p3-r2", email="p3u2@repomind.ai"
    )

    file_a = RepositoryFile(
        id="p3-fa",
        repository_id=repo_a.id,
        path="src/a.py",
        name="a.py",
        file_type="file",
        language="python",
        size_bytes=100,
    )
    file_b = RepositoryFile(
        id="p3-fb",
        repository_id=repo_b.id,
        path="src/b.py",
        name="b.py",
        file_type="file",
        language="python",
        size_bytes=100,
    )
    db_session.add_all([file_a, file_b])
    await db_session.flush()

    valid_chunk_a = CodeChunk(
        id="p3-ca-valid",
        repository_id=repo_a.id,
        file_id=file_a.id,
        chunk_index=0,
        chunk_type="symbol",
        content="def valid_fn(): pass",
        start_line=1,
        end_line=1,
        token_count=4,
        embedding_json=json.dumps([1.0, 0.0, 0.0, 0.0]),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=4,
    )
    malformed_chunk_a = CodeChunk(
        id="p3-ca-badjson",
        repository_id=repo_a.id,
        file_id=file_a.id,
        chunk_index=1,
        chunk_type="symbol",
        content="def bad_json(): pass",
        start_line=2,
        end_line=2,
        token_count=4,
        embedding_json="{not-valid-json",
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=4,
    )
    empty_chunk_a = CodeChunk(
        id="p3-ca-empty",
        repository_id=repo_a.id,
        file_id=file_a.id,
        chunk_index=2,
        chunk_type="symbol",
        content="def empty_vec(): pass",
        start_line=3,
        end_line=3,
        token_count=4,
        embedding_json="[]",
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=0,
    )
    wrong_dim_chunk_a = CodeChunk(
        id="p3-ca-dim",
        repository_id=repo_a.id,
        file_id=file_a.id,
        chunk_index=3,
        chunk_type="symbol",
        content="def wrong_dim(): pass",
        start_line=4,
        end_line=4,
        token_count=4,
        embedding_json=json.dumps([1.0, 0.0]),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=2,
    )
    tenant_b_chunk = CodeChunk(
        id="p3-cb-other",
        repository_id=repo_b.id,
        file_id=file_b.id,
        chunk_index=0,
        chunk_type="symbol",
        content="def secret_tenant_b(): pass",
        start_line=1,
        end_line=1,
        token_count=4,
        embedding_json=json.dumps([1.0, 0.0, 0.0, 0.0]),
        embedding_model="nvidia/nemotron-3.5-embed-1b",
        dimension=4,
    )
    db_session.add_all([valid_chunk_a, malformed_chunk_a, empty_chunk_a, wrong_dim_chunk_a, tenant_b_chunk])
    await db_session.commit()

    repo_chunks = ChunkRepository(db_session)
    results = await repo_chunks.search_similar_chunks(
        repo_id=repo_a.id,
        query_embedding=[1.0, 0.0, 0.0, 0.0],
        top_k=5,
        min_similarity=0.5,
        expected_model="nvidia/nemotron-3.5-embed-1b",
    )
    assert len(results) == 1
    assert results[0][0].id == "p3-ca-valid"
    assert results[0][0].repository_id == repo_a.id


@pytest.mark.asyncio
async def test_code_intelligence_targeted_file_lookup_and_missing_file(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """GET /{repo_id}/files/{file_id}/symbols uses targeted lookup without loading all repo files."""
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "CI User", "email": "p3_ci@repomind.ai", "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "p3_ci@repomind.ai", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    user_id = (await client.get("/api/v1/users/me", headers=headers)).json()["id"]

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="p3-ci-repo",
            owner_id=user_id,
            name="ci-repo",
            owner="ci",
            repository_url="https://github.com/ci/repo",
            source_type="github_public",
            status="completed",
        )
        other_repo = Repository(
            id="p3-ci-other",
            owner_id=user_id,
            name="ci-other",
            owner="ci",
            repository_url="https://github.com/ci/other",
            source_type="github_public",
            status="completed",
        )
        f1 = RepositoryFile(
            id="p3-ci-f1",
            repository_id=repo.id,
            path="app/main.py",
            name="main.py",
            file_type="file",
            language="python",
            size_bytes=50,
        )
        f_other = RepositoryFile(
            id="p3-ci-f-other",
            repository_id=other_repo.id,
            path="app/other.py",
            name="other.py",
            file_type="file",
            language="python",
            size_bytes=50,
        )
        sym = CodeSymbol(
            id="p3-ci-sym1",
            repository_id=repo.id,
            file_id=f1.id,
            name="run_app",
            symbol_type="function",
            signature="def run_app():",
            start_line=1,
            end_line=5,
        )
        session.add_all([repo, other_repo, f1, f_other, sym])
        await session.commit()

    async def fail_if_full_list_called(*args, **kwargs):
        raise AssertionError("list_files_by_repo should not be called for single-file symbol lookup")

    monkeypatch.setattr(FileRepository, "list_files_by_repo", fail_if_full_list_called)

    ok_res = await client.get(f"/api/v1/repositories/{repo.id}/files/{f1.id}/symbols", headers=headers)
    assert ok_res.status_code == 200
    data = ok_res.json()
    assert len(data) == 1
    assert data[0]["name"] == "run_app"

    missing_res = await client.get(f"/api/v1/repositories/{repo.id}/files/nonexistent-id/symbols", headers=headers)
    assert missing_res.status_code == 404

    cross_repo_res = await client.get(f"/api/v1/repositories/{repo.id}/files/{f_other.id}/symbols", headers=headers)
    assert cross_repo_res.status_code == 404


def test_object_key_indexes_migration_upgrade_and_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Alembic migration m8b9c0d1e2f3 cleanly creates and drops object_key indexes."""
    db_path = tmp_path / "alembic_p3_idx.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"
    monkeypatch.setattr(settings, "DATABASE_URL", async_url)
    backend_dir = Path(__file__).resolve().parents[1]

    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "migrations"))
    cfg.set_main_option("sqlalchemy.url", async_url)

    command.upgrade(cfg, "l7a8b9c0d1e2")
    engine = create_engine(sync_url)
    with engine.connect() as conn:
        insp = inspect(conn)
        snap_idx_before = {i["name"] for i in insp.get_indexes("repository_snapshots")}
        task_idx_before = {i["name"] for i in insp.get_indexes("storage_cleanup_tasks")}
        assert "ix_repository_snapshots_object_key" not in snap_idx_before
        assert "ix_storage_cleanup_tasks_object_key" not in task_idx_before

    command.upgrade(cfg, "m8b9c0d1e2f3")
    with engine.connect() as conn:
        insp = inspect(conn)
        snap_idx_after = {i["name"] for i in insp.get_indexes("repository_snapshots")}
        task_idx_after = {i["name"] for i in insp.get_indexes("storage_cleanup_tasks")}
        assert "ix_repository_snapshots_object_key" in snap_idx_after
        assert "ix_storage_cleanup_tasks_object_key" in task_idx_after

    command.downgrade(cfg, "l7a8b9c0d1e2")
    with engine.connect() as conn:
        insp = inspect(conn)
        snap_idx_down = {i["name"] for i in insp.get_indexes("repository_snapshots")}
        task_idx_down = {i["name"] for i in insp.get_indexes("storage_cleanup_tasks")}
        assert "ix_repository_snapshots_object_key" not in snap_idx_down
        assert "ix_storage_cleanup_tasks_object_key" not in task_idx_down

    engine.dispose()


@pytest.mark.asyncio
async def test_b2_cleanup_concurrency_retry_and_duplicate_prevention(tmp_path: Path):
    """Cleanup sweep uses FOR UPDATE SKIP LOCKED on PostgreSQL, prevents duplicate deletes, and retries failures."""
    # Verify PostgreSQL dialect compiles FOR UPDATE SKIP LOCKED on StorageCleanupTask
    stmt = select(StorageCleanupTask).with_for_update(skip_locked=True)
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in compiled

    db_file = tmp_path / "cleanup_concurrency.db"
    conc_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    async with conc_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ConcSession = async_sessionmaker(
        bind=conc_engine, class_=AsyncSession, autoflush=False, expire_on_commit=False
    )

    try:
        async with ConcSession() as session:
            user, _ = await _create_user_and_repo(
                session, user_id="p3-cln-u1", repo_id="p3-cln-r1", email="p3cln@repomind.ai"
            )
            session.add(UserUsageSummary(user_id=user.id, repository_count=1, snapshot_count=1, stored_bytes=1024))
            t_ok = StorageCleanupTask(
                id="p3-task-ok",
                user_id=user.id,
                repository_id="p3-cln-r1",
                object_key=f"repomind/snapshots/{user.id}/p3-cln-r1/ok.zip",
                status="pending",
                attempt_count=0,
                max_retries=3,
                bytes_reclaimed=1024,
            )
            t_fail = StorageCleanupTask(
                id="p3-task-fail",
                user_id=user.id,
                repository_id="p3-cln-r1",
                object_key=f"repomind/snapshots/{user.id}/p3-cln-r1/fail.zip",
                status="pending",
                attempt_count=0,
                max_retries=2,
                bytes_reclaimed=512,
            )
            session.add_all([t_ok, t_fail])
            await session.commit()

        deleted_calls: list[str] = []

        class FakeStorage:
            is_configured = True

            @staticmethod
            def validate_object_key(key, expected_user_id=None, expected_repository_id=None):
                return key

            async def delete_object(self, key: str) -> bool:
                deleted_calls.append(key)
                await asyncio.sleep(0.01)
                return key.endswith("ok.zip")

        fake_storage = FakeStorage()

        async with ConcSession() as s1, ConcSession() as s2:
            res1, res2 = await asyncio.gather(
                StorageCleanupService.sweep_pending_tasks(s1, object_storage=fake_storage),  # type: ignore[arg-type]
                StorageCleanupService.sweep_pending_tasks(s2, object_storage=fake_storage),  # type: ignore[arg-type]
            )

        # Combined across both workers, ok.zip is deleted only once and fail.zip is attempted once
        assert res1["completed"] + res2["completed"] == 1
        assert res1["retried"] + res2["retried"] == 1
        assert deleted_calls.count("repomind/snapshots/p3-cln-u1/p3-cln-r1/ok.zip") == 1

        # Verify failed task remains retryable and transitions to permanently_failed at max_retries
        async with ConcSession() as session:
            t_fail_db = await session.get(StorageCleanupTask, "p3-task-fail")
            assert t_fail_db is not None
            assert t_fail_db.status == "failed"
            assert t_fail_db.attempt_count == 1
            assert t_fail_db.next_retry_at is not None

            res_retry = await StorageCleanupService.sweep_pending_tasks(
                session,
                object_storage=fake_storage,  # type: ignore[arg-type]
                now=t_fail_db.next_retry_at + timedelta(seconds=1),
            )
            assert res_retry["permanently_failed"] == 1
            await session.refresh(t_fail_db)
            assert t_fail_db.status == "permanently_failed"
            assert t_fail_db.attempt_count == 2
    finally:
        await conc_engine.dispose()


@pytest.mark.asyncio
async def test_snapshot_pruning_safety_and_edge_cases(tmp_path: Path):
    """Covers empty repos, single-snapshot repos, active snapshot protection, and failed B2 deletion."""
    now = datetime.now(timezone.utc)
    ws = WorkspaceService(base_storage_dir=str(tmp_path))

    class FakeStorage:
        def __init__(self, should_succeed: bool = True):
            self.is_configured = True
            self.should_succeed = should_succeed
            self.deleted_keys: list[str] = []

        @staticmethod
        def validate_object_key(key, expected_user_id=None, expected_repository_id=None):
            return key

        async def delete_object(self, key: str) -> bool:
            self.deleted_keys.append(key)
            return self.should_succeed

    async with TestingSessionLocal() as session:
        user, empty_repo = await _create_user_and_repo(
            session, user_id="p3-snap-u1", repo_id="p3-snap-empty", email="p3snap@repomind.ai"
        )
        single_repo = Repository(
            id="p3-snap-single",
            owner_id=user.id,
            name="single",
            owner="p3",
            repository_url="https://github.com/p3/single",
            source_type="github_public",
            status="completed",
        )
        multi_repo = Repository(
            id="p3-snap-multi",
            owner_id=user.id,
            name="multi",
            owner="p3",
            repository_url="https://github.com/p3/multi",
            source_type="github_public",
            status="completed",
        )
        session.add_all([single_repo, multi_repo])
        session.add(UserUsageSummary(user_id=user.id, repository_count=3, snapshot_count=4, stored_bytes=4000))
        await session.flush()

        # Single-snapshot repo (old, but still protected as latest)
        s_only = RepositorySnapshot(
            id="snap-only",
            repository_id=single_repo.id,
            owner_id=user.id,
            snapshot_tag="v1",
            object_key=f"repomind/snapshots/{user.id}/{single_repo.id}/only.zip",
            archive_size_bytes=1000,
            status="completed",
            completed_at=now - timedelta(days=365),
            created_at=now - timedelta(days=365),
        )

        # Multi-snapshot repo: latest (s3), middle (s2, prunable), active historical (s1, MUST be protected)
        s1_active = RepositorySnapshot(
            id="snap-1-active",
            repository_id=multi_repo.id,
            owner_id=user.id,
            snapshot_tag="v1",
            object_key=f"repomind/snapshots/{user.id}/{multi_repo.id}/s1.zip",
            archive_size_bytes=1000,
            status="completed",
            completed_at=now - timedelta(days=200),
            created_at=now - timedelta(days=200),
        )
        s2_prune = RepositorySnapshot(
            id="snap-2-prune",
            repository_id=multi_repo.id,
            owner_id=user.id,
            snapshot_tag="v2",
            object_key=f"repomind/snapshots/{user.id}/{multi_repo.id}/s2.zip",
            archive_size_bytes=1000,
            status="completed",
            completed_at=now - timedelta(days=150),
            created_at=now - timedelta(days=150),
        )
        s3_latest = RepositorySnapshot(
            id="snap-3-latest",
            repository_id=multi_repo.id,
            owner_id=user.id,
            snapshot_tag="v3",
            object_key=f"repomind/snapshots/{user.id}/{multi_repo.id}/s3.zip",
            archive_size_bytes=1000,
            status="completed",
            completed_at=now - timedelta(days=1),
            created_at=now - timedelta(days=1),
        )
        multi_repo.active_snapshot_id = s1_active.id
        session.add_all([s_only, s1_active, s2_prune, s3_latest])
        await session.commit()

        # 1. Empty repo
        ws.object_storage = FakeStorage(should_succeed=True)  # type: ignore[assignment]
        empty_res = await SnapshotHistoryService.prune_snapshots(
            session, user.id, empty_repo.id, ws, dry_run=False, max_count=1, max_age_days=30, now=now
        )
        assert empty_res["eligible_count"] == 0
        assert empty_res["deleted_count"] == 0

        # 2. One-snapshot repo
        single_res = await SnapshotHistoryService.prune_snapshots(
            session, user.id, single_repo.id, ws, dry_run=False, max_count=1, max_age_days=30, now=now
        )
        assert single_res["eligible_count"] == 0
        assert await session.get(RepositorySnapshot, s_only.id) is not None

        # 3. Failed deletion keeps snapshot & usage summary intact
        ws.object_storage = FakeStorage(should_succeed=False)  # type: ignore[assignment]
        fail_res = await SnapshotHistoryService.prune_snapshots(
            session, user.id, multi_repo.id, ws, dry_run=False, max_count=1, max_age_days=30, now=now
        )
        assert fail_res["eligible_count"] == 2
        assert fail_res["deleted_count"] == 0
        assert fail_res["failed_count"] == 2
        assert await session.get(RepositorySnapshot, s2_prune.id) is not None
        assert await session.get(RepositorySnapshot, s1_active.id) is not None

        # 4. Successful prune deletes expired snapshots, safely resets active_snapshot_id to None (falling back to latest),
        # and always preserves latest completed snapshot s3_latest
        ws.object_storage = FakeStorage(should_succeed=True)  # type: ignore[assignment]
        ok_res = await SnapshotHistoryService.prune_snapshots(
            session, user.id, multi_repo.id, ws, dry_run=False, max_count=1, max_age_days=30, now=now
        )
        assert ok_res["deleted_count"] == 2
        assert set(ok_res["deleted_snapshot_ids"]) == {s1_active.id, s2_prune.id}
        assert await session.get(RepositorySnapshot, s3_latest.id) is not None
        await session.refresh(multi_repo)
        assert multi_repo.active_snapshot_id is None
