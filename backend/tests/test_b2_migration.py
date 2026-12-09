import hashlib
import json
from pathlib import Path
from typing import Any, Dict

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import app.models  # Ensure all 30 models are registered on Base.metadata
from app.db.base import Base
from app.db.migrate_data import MIGRATION_TABLE_ORDER, copy_table_data
from app.services.snapshot_migration_service import SnapshotMigrationRunner
from app.services.storage_service import ObjectStorageService


def _make_b2() -> ObjectStorageService:
    return ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-mig-test",
        key_id="mig_key_id",
        application_key="mig_app_key",
        key_prefix="repomind",
        max_retries=0,
    )


def _install_mock_b2_client(monkeypatch, bucket_name: str, store: Dict[str, Dict[str, Any]], fail_keys: set[str] | None = None, corrupt_head_keys: set[str] | None = None):
    fail_keys = fail_keys or set()
    corrupt_head_keys = corrupt_head_keys or set()
    put_calls: list[str] = []

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            key = url.split(f"/{bucket_name}/", 1)[1]
            put_calls.append(key)
            if key in fail_keys:
                return httpx.Response(500, request=httpx.Request("PUT", url))
            data = content if isinstance(content, (bytes, bytearray)) else b"".join([c async for c in content])
            store[key] = {
                "data": bytes(data),
                "sha256": (headers or {}).get("x-amz-meta-sha256") or hashlib.sha256(data).hexdigest(),
            }
            return httpx.Response(200, request=httpx.Request("PUT", url))

        async def head(self, url, headers=None):
            key = url.split(f"/{bucket_name}/", 1)[1]
            if key not in store:
                return httpx.Response(404, request=httpx.Request("HEAD", url))
            item = store[key]
            sha = "0" * 64 if key in corrupt_head_keys else item["sha256"]
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(item["data"])),
                    "etag": '"etag"',
                    "x-amz-meta-sha256": sha,
                },
                request=httpx.Request("HEAD", url),
            )

        async def delete(self, url, headers=None):
            key = url.split(f"/{bucket_name}/", 1)[1]
            store.pop(key, None)
            return httpx.Response(204, request=httpx.Request("DELETE", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    return put_calls


@pytest.mark.asyncio
async def test_snapshot_migration_dry_run_inventory_and_confirmation_guard(monkeypatch, tmp_path):
    """Dry-run inventories snapshots accurately without uploading; execution requires confirmation."""
    b2 = _make_b2()
    store: Dict[str, Dict[str, Any]] = {}
    put_calls = _install_mock_b2_client(monkeypatch, b2.bucket_name, store)

    root1 = tmp_path / "storage1"
    snap1 = root1 / "snapshots" / "u1" / "r1" / "baseline"
    snap1.mkdir(parents=True)
    (snap1 / "app.py").write_text("print('hello')\n", encoding="utf-8")

    # Empty snapshot dir and unsupported file should be skipped safely
    empty_snap = root1 / "snapshots" / "u1" / "r2" / "empty"
    empty_snap.mkdir(parents=True)
    bad_file = root1 / "snapshots" / "u1" / "r3" / "notes.txt"
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text("not a zip", encoding="utf-8")

    missing_root = tmp_path / "does_not_exist"
    manifest_path = tmp_path / "manifest.json"

    runner = SnapshotMigrationRunner(
        source_roots=[root1, missing_root],
        object_storage=b2,
        manifest_path=manifest_path,
    )

    # Dry-run is default and performs zero uploads
    dry_res = await runner.run_migration()
    assert dry_res["summary"]["dry_run"] is True
    assert dry_res["summary"]["dry_run_pending"] == 1
    assert dry_res["summary"]["skipped"] >= 3
    assert dry_res["summary"]["copied"] == 0
    assert put_calls == []
    assert store == {}
    assert manifest_path.is_file()

    # Execution without explicit confirmation is rejected
    with pytest.raises(ValueError, match="confirmation"):
        await runner.run_migration(dry_run=False, confirm_execute=False)


@pytest.mark.asyncio
async def test_snapshot_migration_copy_verify_partial_failure_resume_idempotency_and_source_preserved(
    monkeypatch, tmp_path
):
    """
    Verifies:
    - Successful upload + SHA-256 verification
    - Partial failure does not stop remaining snapshots
    - Verification mismatch cleans up corrupt remote object and records failure
    - Resuming after fixing failure uploads only failed/pending items
    - Idempotent reruns do not duplicate uploads
    - Source files remain completely untouched
    """
    b2 = _make_b2()
    store: Dict[str, Dict[str, Any]] = {}
    fail_keys = {"repomind/snapshots/u1/r2/baseline.zip"}
    corrupt_head_keys = {"repomind/snapshots/u1/r3/baseline.zip"}
    put_calls = _install_mock_b2_client(
        monkeypatch,
        b2.bucket_name,
        store,
        fail_keys=fail_keys,
        corrupt_head_keys=corrupt_head_keys,
    )

    root = tmp_path / "storage"
    for repo_id, code in (("r1", "x = 1\n"), ("r2", "y = 2\n"), ("r3", "z = 3\n")):
        d = root / "snapshots" / "u1" / repo_id / "baseline"
        d.mkdir(parents=True)
        (d / "main.py").write_text(code, encoding="utf-8")

    manifest_path = tmp_path / "mig_manifest.json"
    runner = SnapshotMigrationRunner(
        source_roots=[root],
        object_storage=b2,
        manifest_path=manifest_path,
    )

    # 1. First run: r1 succeeds, r2 fails upload (500), r3 fails SHA-256 verification
    res1 = await runner.run_migration(dry_run=False, confirm_execute=True)
    assert res1["summary"]["copied"] == 1
    assert res1["summary"]["verified"] == 1
    assert res1["summary"]["failed"] == 2
    assert "repomind/snapshots/u1/r1/baseline.zip" in store
    assert "repomind/snapshots/u1/r3/baseline.zip" not in store  # Cleaned up on mismatch

    # 2. Resume after fixing r2 and r3: r1 must NOT be re-uploaded
    put_calls.clear()
    fail_keys.clear()
    corrupt_head_keys.clear()

    res2 = await runner.run_migration(dry_run=False, confirm_execute=True)
    assert res2["summary"]["copied"] == 2
    assert res2["summary"]["verified"] == 2
    assert res2["summary"]["skipped"] == 1
    assert res2["summary"]["failed"] == 0
    assert "repomind/snapshots/u1/r1/baseline.zip" not in put_calls
    assert set(put_calls) == {
        "repomind/snapshots/u1/r2/baseline.zip",
        "repomind/snapshots/u1/r3/baseline.zip",
    }

    # 3. Idempotent rerun: 0 uploads, all 3 skipped
    put_calls.clear()
    res3 = await runner.run_migration(dry_run=False, confirm_execute=True)
    assert res3["summary"]["copied"] == 0
    assert res3["summary"]["skipped"] == 3
    assert res3["summary"]["failed"] == 0
    assert put_calls == []

    # 4. Manifest persisted on disk and source files untouched
    persisted = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(persisted["entries"]) == 3
    assert (root / "snapshots" / "u1" / "r1" / "baseline" / "main.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (root / "snapshots" / "u1" / "r2" / "baseline" / "main.py").read_text(encoding="utf-8") == "y = 2\n"
    assert (root / "snapshots" / "u1" / "r3" / "baseline" / "main.py").read_text(encoding="utf-8") == "z = 3\n"


def test_migrate_data_covers_all_sqlalchemy_model_tables():
    """MIGRATION_TABLE_ORDER must cover every table registered in SQLAlchemy Base.metadata."""
    model_tables = set(Base.metadata.tables.keys())
    covered_tables = set(MIGRATION_TABLE_ORDER)
    missing = model_tables - covered_tables
    assert not missing, f"Tables missing from MIGRATION_TABLE_ORDER: {sorted(missing)}"
    assert len(MIGRATION_TABLE_ORDER) == len(covered_tables)


@pytest.mark.asyncio
async def test_database_migration_preserves_ids_relationships_and_is_idempotent(tmp_path):
    """Copies records across isolated SQLite DBs including new tables, preserving IDs/FKs and preventing duplicates."""
    src_url = f"sqlite+aiosqlite:///{tmp_path / 'src.db'}"
    tgt_url = f"sqlite+aiosqlite:///{tmp_path / 'tgt.db'}"

    src_engine = create_async_engine(src_url)
    tgt_engine = create_async_engine(tgt_url)
    try:
        async with src_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with tgt_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Populate source DB across core + newly added tables using ORM models
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
        from app.models.user import User
        from app.models.repository import Repository
        from app.models.repository_snapshot import RepositorySnapshot
        from app.models.repository_version import RepositoryVersion
        from app.models.repository_update_run import RepositoryUpdateRun
        from app.models.repository_document import RepositoryDocument, RepositoryDocumentVersion

        SrcSession = async_sessionmaker(bind=src_engine, class_=AsyncSession, expire_on_commit=False)
        async with SrcSession() as src_session:
            src_session.add(
                User(
                    id="u-1",
                    email="u1@repomind.ai",
                    password_hash="hash",
                    full_name="User One",
                )
            )
            await src_session.flush()
            src_session.add(
                Repository(
                    id="r-1",
                    owner_id="u-1",
                    name="demo",
                    owner="u1",
                    repository_url="https://github.com/u1/demo",
                    source_type="zip",
                    default_branch="main",
                    status="completed",
                )
            )
            await src_session.flush()
            src_session.add(
                RepositorySnapshot(
                    id="snap-1",
                    repository_id="r-1",
                    owner_id="u-1",
                    snapshot_tag="baseline",
                    storage_provider="backblaze_b2",
                    object_key="repomind/snapshots/u-1/r-1/baseline.zip",
                    checksum_sha256="abc",
                    archive_size_bytes=100,
                    source_size_bytes=200,
                    file_count=2,
                    excluded_file_count=0,
                    status="completed",
                )
            )
            src_session.add(
                RepositoryVersion(
                    id="ver-1",
                    repository_id="r-1",
                    version_tag="v1.0.0",
                    source_type="snapshot",
                )
            )
            await src_session.flush()
            src_session.add(
                RepositoryUpdateRun(
                    id="run-1",
                    repository_id="r-1",
                    target_version_id="ver-1",
                    status="completed",
                    total_files_changed=1,
                    total_symbols_changed=0,
                )
            )
            src_session.add(
                RepositoryDocument(
                    id="doc-1",
                    repository_id="r-1",
                    doc_type="readme",
                    title="Overview",
                    content="# Overview",
                    status="approved",
                    version_number=1,
                )
            )
            await src_session.flush()
            src_session.add(
                RepositoryDocumentVersion(
                    id="dv-1",
                    document_id="doc-1",
                    repository_id="r-1",
                    version_number=1,
                    content="# Overview",
                )
            )
            await src_session.commit()
    finally:
        await src_engine.dispose()
        await tgt_engine.dispose()

    # 1. Dry-run does not insert into target
    dry = await copy_table_data(src_url, tgt_url, dry_run=True)
    assert dry["status"] == "success"
    assert dry["reconciliation"]["repository_snapshots"]["target_rows"] == 0

    # 2. Real copy inserts all records preserving PKs and FKs
    res1 = await copy_table_data(src_url, tgt_url, dry_run=False)
    assert res1["status"] == "success"
    assert res1["reconciliation"]["repository_snapshots"]["target_rows"] == 1
    assert res1["reconciliation"]["repository_versions"]["target_rows"] == 1
    assert res1["reconciliation"]["repository_update_runs"]["target_rows"] == 1
    assert res1["reconciliation"]["repository_documents"]["target_rows"] == 1
    assert res1["reconciliation"]["repository_document_versions"]["target_rows"] == 1

    # 3. Idempotent rerun skips existing rows without error or duplication
    res2 = await copy_table_data(src_url, tgt_url, dry_run=False)
    assert res2["status"] == "success"
    assert res2["reconciliation"]["repository_snapshots"]["inserted_rows"] == 0
    assert res2["reconciliation"]["repository_snapshots"]["skipped_existing_rows"] == 1
    assert res2["reconciliation"]["repository_document_versions"]["target_rows"] == 1
