import hashlib
import shutil
from typing import Any, Dict, Optional

import httpx
import pytest
from httpx import AsyncClient

from app.core.exceptions import BadRequestException, ForbiddenException
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.services.storage_service import ObjectStorageService
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


def _make_b2() -> ObjectStorageService:
    return ObjectStorageService(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-snapshots",
        key_id="key123",
        application_key="secret456",
        key_prefix="repomind",
    )


def test_b2_key_validation_exclusions_and_packaging(tmp_path):
    b2 = _make_b2()

    # Valid keys
    snap_key = b2.build_snapshot_key("user-1", "repo-1", "abc123")
    assert snap_key == "repomind/snapshots/user-1/repo-1/abc123.zip"
    assert b2.validate_object_key(snap_key, expected_user_id="user-1", expected_repository_id="repo-1") == snap_key

    file_key = b2.build_file_object_key("user-1", "repo-1", "abc123", "src/app.ts")
    assert file_key == "repomind/repos/user-1/repo-1/abc123/files/src/app.ts"

    # Path traversal & cross-tenant rejection
    with pytest.raises(BadRequestException):
        b2.validate_object_key("repomind/snapshots/../secret.zip")
    with pytest.raises(BadRequestException):
        b2.build_file_object_key("user-1", "repo-1", "abc123", "../../etc/passwd")
    with pytest.raises(ForbiddenException):
        b2.validate_object_key(snap_key, expected_user_id="user-2", expected_repository_id="repo-1")
    with pytest.raises(ForbiddenException):
        b2.validate_object_key(snap_key, expected_user_id="user-1", expected_repository_id="repo-999")

    # Packaging excludes secrets, binaries, node_modules, oversized files; keeps .env.example & source
    src = tmp_path / "repo"
    (src / "src").mkdir(parents=True)
    (src / "node_modules" / "pkg").mkdir(parents=True)
    (src / ".git").mkdir(parents=True)
    (src / "src" / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (src / ".env.example").write_text("APP_ENV=development\n", encoding="utf-8")
    (src / ".env").write_text("SECRET=12345\n", encoding="utf-8")
    (src / "private.pem").write_text("-----BEGIN RSA PRIVATE KEY-----\n", encoding="utf-8")
    (src / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;", encoding="utf-8")
    (src / ".git" / "config").write_text("[core]", encoding="utf-8")
    (src / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    (src / "huge.ts").write_text("x" * 5000, encoding="utf-8")

    archive_bytes, manifest = b2.package_filtered_snapshot(src, max_file_size_bytes=1024)
    assert manifest["included_file_count"] == 2
    assert set(manifest["files"].keys()) == {".env.example", "src/index.ts"}
    assert manifest["excluded_file_count"] >= 4
    assert manifest["archive_sha256"] == hashlib.sha256(archive_bytes).hexdigest()


@pytest.mark.asyncio
async def test_b2_s3_operations_checksum_and_interruption(monkeypatch, tmp_path):
    b2 = _make_b2()
    bucket_store: Dict[str, bytes] = {}
    corrupt_next_get = {"flag": False}
    force_wrong_head_len = {"flag": False}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            bucket_store[key] = content
            return httpx.Response(200, request=httpx.Request("PUT", url))

        async def get(self, url, headers=None):
            if "list-type=2" in url:
                xml = '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult>'
                for k, v in bucket_store.items():
                    xml += f"<Contents><Key>{k}</Key><Size>{len(v)}</Size><ETag>\"abc\"</ETag></Contents>"
                xml += "</ListBucketResult>"
                return httpx.Response(200, text=xml, request=httpx.Request("GET", url))
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            if key not in bucket_store:
                return httpx.Response(404, request=httpx.Request("GET", url))
            data = b"corrupted" if corrupt_next_get["flag"] else bucket_store[key]
            return httpx.Response(200, content=data, request=httpx.Request("GET", url))

        async def head(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            if key not in bucket_store:
                return httpx.Response(404, request=httpx.Request("HEAD", url))
            size = 1 if force_wrong_head_len["flag"] else len(bucket_store[key])
            return httpx.Response(
                200,
                headers={"content-length": str(size), "etag": '"etag1"'},
                request=httpx.Request("HEAD", url),
            )

        async def delete(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            bucket_store.pop(key, None)
            return httpx.Response(204, request=httpx.Request("DELETE", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    src = tmp_path / "repo"
    src.mkdir()
    (src / "main.py").write_text("print('b2')\n", encoding="utf-8")

    # 1. Interrupted/size-mismatch upload fails verification and cleans up partial object
    force_wrong_head_len["flag"] = True
    bad_res = await b2.upload_verified_snapshot("u1", "r1", src, "sha1")
    assert bad_res["verified"] is False
    assert "mismatch" in bad_res["error"].lower()
    assert await b2.exists(bad_res["object_key"]) is False

    # 2. Successful verified upload + idempotent reuse + list + checksum download + delete
    force_wrong_head_len["flag"] = False
    ok_res = await b2.upload_verified_snapshot("u1", "r1", src, "sha1")
    assert ok_res["verified"] is True
    assert ok_res["reused_existing"] is False
    assert await b2.exists(ok_res["object_key"]) is True

    # Idempotent second upload reuses existing object
    reuse_res = await b2.upload_verified_snapshot("u1", "r1", src, "sha1")
    assert reuse_res["verified"] is True
    assert reuse_res["reused_existing"] is True

    listed = await b2.list_objects("repomind/snapshots/u1/r1")
    assert len(listed) == 1
    assert listed[0]["key"] == ok_res["object_key"]

    # Checksum mismatch rejected on download
    corrupt_next_get["flag"] = True
    assert await b2.download_bytes(ok_res["object_key"], expected_sha256=ok_res["checksum_sha256"]) is None

    # Valid download succeeds
    corrupt_next_get["flag"] = False
    dl = await b2.download_bytes(ok_res["object_key"], expected_sha256=ok_res["checksum_sha256"])
    assert dl is not None and len(dl) == ok_res["archive_size_bytes"]

    # Safe delete
    assert await b2.delete_object(ok_res["object_key"]) is True
    assert await b2.exists(ok_res["object_key"]) is False


@pytest.mark.asyncio
async def test_b2_supabase_snapshot_explorer_hydration_and_migration(
    client: AsyncClient, monkeypatch, tmp_path
):
    from app.api.v1.endpoints import repositories as repo_endpoints

    b2 = _make_b2()
    memory_bucket: Dict[str, bytes] = {}

    async def fake_upload(object_key: str, data: bytes, content_type: str = "application/octet-stream") -> bool:
        memory_bucket[object_key] = data
        return True

    async def fake_download(object_key: str, expected_sha256: Optional[str] = None) -> Optional[bytes]:
        raw = memory_bucket.get(object_key)
        if raw is None:
            return None
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
            return None
        return raw

    async def fake_head(object_key: str) -> Optional[Dict[str, Any]]:
        raw = memory_bucket.get(object_key)
        if raw is None:
            return None
        return {"key": object_key, "content_length": len(raw), "etag": "e1"}

    async def fake_delete(object_key: str) -> bool:
        memory_bucket.pop(object_key, None)
        return True

    monkeypatch.setattr(b2, "upload_bytes", fake_upload)
    monkeypatch.setattr(b2, "download_bytes", fake_download)
    monkeypatch.setattr(b2, "head_object", fake_head)
    monkeypatch.setattr(b2, "delete_object", fake_delete)

    ws_svc = WorkspaceService(base_storage_dir=str(tmp_path / "storage"), object_storage=b2)
    monkeypatch.setattr(repo_endpoints, "workspace_service", ws_svc)

    # Register Owner and Other user
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "B2 Owner", "email": "b2owner@repomind.ai", "password": "Password123!"},
    )
    login_a = await client.post(
        "/api/v1/auth/login",
        json={"email": "b2owner@repomind.ai", "password": "Password123!"},
    )
    headers_a = {"Authorization": f"Bearer {login_a.json()['access_token']}"}
    user_a = (await client.get("/api/v1/users/me", headers=headers_a)).json()["id"]

    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "B2 Other", "email": "b2other@repomind.ai", "password": "Password123!"},
    )
    login_b = await client.post(
        "/api/v1/auth/login",
        json={"email": "b2other@repomind.ai", "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="repo-b2-1",
            owner_id=user_a,
            name="b2-demo",
            owner="b2owner",
            repository_url="https://github.com/b2owner/b2-demo",
            source_type="github_public",
            current_commit_sha="deadbeef1234",
            status="completed",
        )
        session.add(repo)
        await session.flush()
        session.add(
            RepositoryFile(
                id="f-b2-ts",
                repository_id="repo-b2-1",
                path="src/server.ts",
                name="server.ts",
                extension=".ts",
                file_type="file",
                size_bytes=32,
                is_binary=False,
                language="TypeScript",
            )
        )
        await session.commit()

    # Prepare local snapshot and test safe copy-and-verify migration
    snap_dir = ws_svc.get_snapshot_path(user_a, "repo-b2-1", "deadbeef1234")
    (snap_dir / "src").mkdir(parents=True, exist_ok=True)
    (snap_dir / "src" / "server.ts").write_text("export const port = 3000;\n", encoding="utf-8")

    async with TestingSessionLocal() as session:
        mig = await ws_svc.migrate_local_snapshots_to_b2(session)
        assert mig["migrated"] == 1
        assert mig["failed"] == 0

    # Local snapshot preserved after migration!
    assert (snap_dir / "src" / "server.ts").exists()

    # Snapshots endpoint returns verified B2 metadata for Owner, 403 for Other user
    snap_res = await client.get("/api/v1/repositories/repo-b2-1/snapshots", headers=headers_a)
    assert snap_res.status_code == 200
    snaps = snap_res.json()
    assert len(snaps) == 1
    assert snaps[0]["status"] == "completed"
    assert snaps[0]["storage_provider"] == "backblaze_b2"
    assert snaps[0]["commit_sha"] == "deadbeef1234"

    assert (await client.get("/api/v1/repositories/repo-b2-1/snapshots", headers=headers_b)).status_code == 403

    # Wipe local storage (simulate Render ephemeral reset) -> Project Explorer hydrates from B2!
    shutil.rmtree(tmp_path / "storage", ignore_errors=True)
    exp_res = await client.get(
        "/api/v1/repositories/repo-b2-1/files/content?path=src/server.ts",
        headers=headers_a,
    )
    assert exp_res.status_code == 200
    assert exp_res.json()["source_available"] is True
    assert "export const port = 3000;" in exp_res.json()["content"]

    # Cross-tenant Project Explorer blocked
    assert (
        await client.get("/api/v1/repositories/repo-b2-1/files/content?path=src/server.ts", headers=headers_b)
    ).status_code == 403


@pytest.mark.asyncio
async def test_upload_verified_snapshot_checksum_reuse_and_head_none_regression(monkeypatch, tmp_path):
    b2 = _make_b2()
    src = tmp_path / "repo"
    src.mkdir()
    (src / "app.py").write_text("print('verified')\n", encoding="utf-8")

    expected_bytes, expected_manifest = b2.package_filtered_snapshot(src)
    expected_sha = expected_manifest["archive_sha256"]
    expected_size = len(expected_bytes)
    object_key = b2.build_snapshot_key("user-1", "repo-1", "snap-1")

    # 1. Existing object with matching size AND matching checksum -> reused without PUT
    bucket_store: Dict[str, bytes] = {object_key: expected_bytes}
    put_calls = {"count": 0}
    head_returns_none = {"flag": False}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            put_calls["count"] += 1
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            bucket_store[key] = content
            return httpx.Response(200, request=httpx.Request("PUT", url))

        async def get(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            if key not in bucket_store:
                return httpx.Response(404, request=httpx.Request("GET", url))
            return httpx.Response(200, content=bucket_store[key], request=httpx.Request("GET", url))

        async def head(self, url, headers=None):
            if head_returns_none["flag"]:
                return httpx.Response(503, request=httpx.Request("HEAD", url))
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            if key not in bucket_store:
                return httpx.Response(404, request=httpx.Request("HEAD", url))
            return httpx.Response(
                200,
                headers={"content-length": str(len(bucket_store[key])), "etag": '"etag1"'},
                request=httpx.Request("HEAD", url),
            )

        async def delete(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            bucket_store.pop(key, None)
            return httpx.Response(204, request=httpx.Request("DELETE", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    reuse_ok = await b2.upload_verified_snapshot("user-1", "repo-1", src, "snap-1")
    assert reuse_ok["verified"] is True
    assert reuse_ok["reused_existing"] is True
    assert reuse_ok["checksum_sha256"] == expected_sha
    assert put_calls["count"] == 0

    # 2. Existing object with SAME size but DIFFERENT content -> NOT reused; overwritten & verified
    different_same_size = b"X" * expected_size
    assert len(different_same_size) == expected_size
    assert hashlib.sha256(different_same_size).hexdigest() != expected_sha
    bucket_store[object_key] = different_same_size

    overwrite_res = await b2.upload_verified_snapshot("user-1", "repo-1", src, "snap-1")
    assert overwrite_res["verified"] is True
    assert overwrite_res["reused_existing"] is False
    assert put_calls["count"] == 1
    assert bucket_store[object_key] == expected_bytes
    assert hashlib.sha256(bucket_store[object_key]).hexdigest() == expected_sha

    # 3. HEAD returning None after upload -> MUST fail verification (never verified=True)
    bucket_store.clear()
    put_calls["count"] = 0
    head_returns_none["flag"] = True

    head_fail_res = await b2.upload_verified_snapshot("user-1", "repo-1", src, "snap-1")
    assert put_calls["count"] == 1
    assert head_fail_res["verified"] is False
    assert "head verification failed" in head_fail_res["error"].lower()


@pytest.mark.asyncio
async def test_ingestion_pipeline_b2_snapshot_failure_and_local_fallback(client: AsyncClient, monkeypatch, tmp_path):
    import zipfile
    from sqlalchemy import select
    from app.models.ingestion_job import RepositoryIngestionJob
    from app.models.user import User
    from app.services.ingestion_service import IngestionService

    def _build_sample_zip(zip_path):
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("main.py", "print('hello repomind')\n")
        return zip_path

    async def _seed_repo_and_job(suffix: str):
        async with TestingSessionLocal() as session:
            user = User(
                id=f"user-ing-{suffix}",
                email=f"ing-{suffix}@repomind.ai",
                full_name="Ingestion Tester",
                password_hash="hashed-password",
            )
            session.add(user)
            await session.flush()

            repo = Repository(
                id=f"repo-ing-{suffix}",
                owner_id=user.id,
                name=f"demo-{suffix}",
                owner="ingtester",
                repository_url=f"zip://demo-{suffix}",
                source_type="zip_upload",
                status="queued",
            )
            session.add(repo)
            await session.flush()

            job = RepositoryIngestionJob(
                id=f"job-ing-{suffix}",
                repository_id=repo.id,
                status="queued",
            )
            session.add(job)
            await session.commit()
            return user.id, repo.id, job.id

    # 1. B2 configured + persist_verified_snapshot returns status="failed" -> ingestion MUST fail
    b2_fail = _make_b2()

    async def always_fail_upload(object_key: str, data: bytes, content_type: str = "application/octet-stream") -> bool:
        return False

    async def always_none_head(object_key: str):
        return None

    monkeypatch.setattr(b2_fail, "upload_bytes", always_fail_upload)
    monkeypatch.setattr(b2_fail, "head_object", always_none_head)

    ws_fail = WorkspaceService(base_storage_dir=str(tmp_path / "ws_fail"), object_storage=b2_fail)
    user_1, repo_1, job_1 = await _seed_repo_and_job("fail")
    zip_1 = _build_sample_zip(tmp_path / "repo1.zip")

    await IngestionService(workspace_service=ws_fail).run_pipeline(
        repository_id=repo_1,
        job_id=job_1,
        user_id=user_1,
        zip_file_path=zip_1,
    )

    async with TestingSessionLocal() as session:
        r1 = await session.get(Repository, repo_1)
        j1 = await session.get(RepositoryIngestionJob, job_1)
        assert r1 is not None and r1.status == "failed"
        assert j1 is not None and j1.status == "failed"
        assert j1.retry_count == 1
        assert "snapshot persistence failed" in (j1.error_message or "").lower()

    # 2. B2 configured + persist_verified_snapshot raises exception -> ingestion MUST fail
    b2_exc = _make_b2()
    ws_exc = WorkspaceService(base_storage_dir=str(tmp_path / "ws_exc"), object_storage=b2_exc)

    async def raise_snapshot_error(*args, **kwargs):
        raise RuntimeError("B2 network outage")

    monkeypatch.setattr(ws_exc, "persist_verified_snapshot", raise_snapshot_error)
    user_2, repo_2, job_2 = await _seed_repo_and_job("exc")
    zip_2 = _build_sample_zip(tmp_path / "repo2.zip")

    await IngestionService(workspace_service=ws_exc).run_pipeline(
        repository_id=repo_2,
        job_id=job_2,
        user_id=user_2,
        zip_file_path=zip_2,
    )

    async with TestingSessionLocal() as session:
        r2 = await session.get(Repository, repo_2)
        j2 = await session.get(RepositoryIngestionJob, job_2)
        assert r2 is not None and r2.status == "failed"
        assert j2 is not None and j2.status == "failed"
        assert j2.retry_count == 1
        assert "b2 network outage" in (j2.error_message or "").lower()

    # 3. B2 NOT configured -> existing local-storage behavior preserved (completes normally)
    local_only = ObjectStorageService(endpoint_url="", region="", bucket_name="", key_id="", application_key="")
    assert local_only.is_configured is False
    ws_local = WorkspaceService(base_storage_dir=str(tmp_path / "ws_local"), object_storage=local_only)
    user_3, repo_3, job_3 = await _seed_repo_and_job("local")
    zip_3 = _build_sample_zip(tmp_path / "repo3.zip")

    await IngestionService(workspace_service=ws_local).run_pipeline(
        repository_id=repo_3,
        job_id=job_3,
        user_id=user_3,
        zip_file_path=zip_3,
    )

    async with TestingSessionLocal() as session:
        r3 = await session.get(Repository, repo_3)
        j3 = await session.get(RepositoryIngestionJob, job_3)
        snaps_3 = (
            await session.execute(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == repo_3))
        ).scalars().all()
        assert r3 is not None and r3.status == "completed"
        assert j3 is not None and j3.status == "completed"
        assert len(snaps_3) == 1
        assert snaps_3[0].storage_provider == "local"
        assert snaps_3[0].status == "completed"

    # 3b. B2 NOT configured + snapshot exception -> still swallowed as warning and completes
    ws_local_warn = WorkspaceService(base_storage_dir=str(tmp_path / "ws_local_warn"), object_storage=local_only)
    monkeypatch.setattr(ws_local_warn, "persist_verified_snapshot", raise_snapshot_error)
    user_4, repo_4, job_4 = await _seed_repo_and_job("local-warn")
    zip_4 = _build_sample_zip(tmp_path / "repo4.zip")

    await IngestionService(workspace_service=ws_local_warn).run_pipeline(
        repository_id=repo_4,
        job_id=job_4,
        user_id=user_4,
        zip_file_path=zip_4,
    )

    async with TestingSessionLocal() as session:
        r4 = await session.get(Repository, repo_4)
        j4 = await session.get(RepositoryIngestionJob, job_4)
        assert r4 is not None and r4.status == "completed"
        assert j4 is not None and j4.status == "completed"
