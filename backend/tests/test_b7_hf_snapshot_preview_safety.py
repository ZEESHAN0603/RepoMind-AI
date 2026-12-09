import hashlib
import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.api.v1.endpoints import repositories as repositories_ep
from app.core.config import settings
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.services.snapshot_history_service import SnapshotHistoryService
from app.services.storage_service import ObjectStorageService
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


def _build_zip_bytes(files: Dict[str, str]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            zf.writestr(path, content)
    raw = buf.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    return raw, sha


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


@pytest.mark.asyncio
async def test_historical_preview_workspace_isolation_and_file_preview(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    1. Selecting a historical snapshot does not mutate the latest ingestion workspace.
    2. Historical snapshots extract into separate directories.
    3. Switching between two historical snapshots does not mix files.
    4. A newer-only file does not appear in an older snapshot preview.
    5. A deleted historical file returns 404.
    6. Historical file retrieval never falls back to the latest workspace.
    10. Returning to latest restores latest file-preview behavior.
    11. Historical selection does not change latest analysis context.
    12. Ingestion workspace preparation preserves isolated snapshot preview directories.
    """
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(repositories_ep, "workspace_service", WorkspaceService())

    user_id, headers = await _register_and_login(
        client, "b7hf_owner@repomind.ai", "B7HF Owner"
    )

    zip_v1, sha_v1 = _build_zip_bytes(
        {
            "app.py": "print('v1')\n",
            "deleted_in_v3.py": "# existed in v1\n",
        }
    )
    zip_v2, sha_v2 = _build_zip_bytes(
        {
            "app.py": "print('v2')\n",
            "v2_only.py": "# only in v2\n",
        }
    )
    zip_v3, sha_v3 = _build_zip_bytes(
        {
            "app.py": "print('v3-latest')\n",
            "newer_only.py": "# only in latest v3\n",
        }
    )

    object_map = {
        f"repomind/snapshots/{user_id}/b7hf-repo-1/v1.zip": zip_v1,
        f"repomind/snapshots/{user_id}/b7hf-repo-1/v2.zip": zip_v2,
        f"repomind/snapshots/{user_id}/b7hf-repo-1/v3.zip": zip_v3,
    }

    monkeypatch.setattr(ObjectStorageService, "is_configured", property(lambda self: True))

    async def fake_download_to_file(
        self, object_key: str, dest_path: Path, expected_sha256: str | None = None
    ):
        data = object_map[object_key]
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return True, None

    monkeypatch.setattr(ObjectStorageService, "download_to_file", fake_download_to_file)

    t1 = datetime.now(timezone.utc) - timedelta(days=3)
    t2 = datetime.now(timezone.utc) - timedelta(days=2)
    t3 = datetime.now(timezone.utc) - timedelta(hours=1)

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="b7hf-repo-1",
            owner_id=user_id,
            name="B7HFRepo",
            owner="b7hf",
            repository_url="https://github.com/b7hf/repo",
            source_type="github_public",
            current_commit_sha="sha3333",
            status="completed",
        )
        session.add(repo)
        await session.flush()

        s1 = RepositorySnapshot(
            id="snap-v1",
            repository_id=repo.id,
            owner_id=user_id,
            commit_sha="sha1111",
            commit_message="v1",
            snapshot_tag="commit:sha1111",
            object_key=f"repomind/snapshots/{user_id}/b7hf-repo-1/v1.zip",
            checksum_sha256=sha_v1,
            archive_size_bytes=len(zip_v1),
            status="completed",
            completed_at=t1,
            created_at=t1,
        )
        s2 = RepositorySnapshot(
            id="snap-v2",
            repository_id=repo.id,
            owner_id=user_id,
            commit_sha="sha2222",
            commit_message="v2",
            snapshot_tag="commit:sha2222",
            object_key=f"repomind/snapshots/{user_id}/b7hf-repo-1/v2.zip",
            checksum_sha256=sha_v2,
            archive_size_bytes=len(zip_v2),
            status="completed",
            completed_at=t2,
            created_at=t2,
        )
        s3 = RepositorySnapshot(
            id="snap-v3",
            repository_id=repo.id,
            owner_id=user_id,
            commit_sha="sha3333",
            commit_message="v3",
            snapshot_tag="commit:sha3333",
            object_key=f"repomind/snapshots/{user_id}/b7hf-repo-1/v3.zip",
            checksum_sha256=sha_v3,
            archive_size_bytes=len(zip_v3),
            status="completed",
            completed_at=t3,
            created_at=t3,
        )
        session.add_all([s1, s2, s3])
        session.add_all(
            [
                RepositoryFile(
                    id="file-app",
                    repository_id=repo.id,
                    path="app.py",
                    name="app.py",
                    extension=".py",
                    language="python",
                    size_bytes=20,
                ),
                RepositoryFile(
                    id="file-newer",
                    repository_id=repo.id,
                    path="newer_only.py",
                    name="newer_only.py",
                    extension=".py",
                    language="python",
                    size_bytes=20,
                ),
            ]
        )
        await session.commit()

    ws_service = WorkspaceService()
    main_ws = ws_service.get_repository_workspace_path(user_id, "b7hf-repo-1")
    main_ws.mkdir(parents=True, exist_ok=True)
    (main_ws / "app.py").write_text("print('v3-latest')\n", encoding="utf-8")
    (main_ws / "newer_only.py").write_text("# only in latest v3\n", encoding="utf-8")

    # Select v1 as historical preview
    sel_v1 = await client.post(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v1/select",
        headers=headers,
    )
    assert sel_v1.status_code == 200
    assert (main_ws / "app.py").read_text(encoding="utf-8") == "print('v3-latest')\n"
    assert (main_ws / "newer_only.py").exists()

    snap_v1_dir = ws_service.get_snapshot_preview_workspace_path(
        user_id, "b7hf-repo-1", "snap-v1"
    )
    assert snap_v1_dir.exists()
    assert (snap_v1_dir / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert not (snap_v1_dir / "newer_only.py").exists()

    # Historical file preview reads v1, never falls back to latest
    v1_app = await client.get(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v1/files/content",
        params={"path": "app.py"},
        headers=headers,
    )
    assert v1_app.status_code == 200
    v1_body = v1_app.json()
    assert v1_body["content"] == "print('v1')\n"
    assert v1_body["is_historical_preview"] is True
    assert v1_body["snapshot_context"] == "historical_preview"
    assert v1_body["analysis_context"] == "latest"

    missing_newer = await client.get(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v1/files/content",
        params={"path": "newer_only.py"},
        headers=headers,
    )
    assert missing_newer.status_code == 404

    # Latest file endpoint still serves latest analysis context
    latest_file_res = await client.get(
        "/api/v1/repositories/b7hf-repo-1/files/content",
        params={"path": "app.py"},
        headers=headers,
    )
    assert latest_file_res.status_code == 200
    latest_file_body = latest_file_res.json()
    assert latest_file_body["content"].strip() == "print('v3-latest')"
    assert latest_file_body["snapshot_context"] == "latest"
    assert latest_file_body["analysis_context"] == "latest"

    # Switch to v2 -> separate directory, no mixing with v1
    sel_v2 = await client.post(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v2/select",
        headers=headers,
    )
    assert sel_v2.status_code == 200
    snap_v2_dir = ws_service.get_snapshot_preview_workspace_path(
        user_id, "b7hf-repo-1", "snap-v2"
    )
    assert snap_v2_dir.exists()
    assert snap_v2_dir != snap_v1_dir
    assert not (snap_v2_dir / "deleted_in_v3.py").exists()

    v2_missing_v1_file = await client.get(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v2/files/content",
        params={"path": "deleted_in_v3.py"},
        headers=headers,
    )
    assert v2_missing_v1_file.status_code == 404

    v2_only = await client.get(
        "/api/v1/repositories/b7hf-repo-1/snapshots/snap-v2/files/content",
        params={"path": "v2_only.py"},
        headers=headers,
    )
    assert v2_only.status_code == 200
    assert v2_only.json()["content"] == "# only in v2\n"

    # Ingestion workspace preparation cleans main workspace but preserves snapshots/
    ws_service.prepare_repository_workspace(user_id, "b7hf-repo-1", clean=True)
    assert not (main_ws / "app.py").exists()
    assert (snap_v1_dir / "app.py").exists()
    assert (snap_v2_dir / "v2_only.py").exists()

    # Return to latest clears active_snapshot_id
    ret_latest = await client.post(
        "/api/v1/repositories/b7hf-repo-1/snapshots/select-latest",
        headers=headers,
    )
    assert ret_latest.status_code == 200
    assert ret_latest.json()["active_snapshot_id"] is None

    async with TestingSessionLocal() as session:
        repo_row = (
            await session.execute(select(Repository).where(Repository.id == "b7hf-repo-1"))
        ).scalar_one()
        assert repo_row.active_snapshot_id is None
        assert repo_row.current_commit_sha == "sha3333"


@pytest.mark.asyncio
async def test_historical_preview_ownership_cross_repo_and_extraction_failure(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    7. Repository ownership is enforced.
    8. A snapshot belonging to another repository is rejected.
    9. Extraction failure does not corrupt the latest workspace.
    """
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(repositories_ep, "workspace_service", WorkspaceService())

    user_a, headers_a = await _register_and_login(
        client, "b7hf_a@repomind.ai", "User A"
    )
    user_b, headers_b = await _register_and_login(
        client, "b7hf_b@repomind.ai", "User B"
    )

    async with TestingSessionLocal() as session:
        repo_a1 = Repository(
            id="b7hf-a1",
            owner_id=user_a,
            name="A1",
            owner="a",
            repository_url="https://github.com/a/1",
            source_type="github_public",
            current_commit_sha="sha-a1",
            status="completed",
        )
        repo_a2 = Repository(
            id="b7hf-a2",
            owner_id=user_a,
            name="A2",
            owner="a",
            repository_url="https://github.com/a/2",
            source_type="github_public",
            current_commit_sha="sha-a2",
            status="completed",
        )
        session.add_all([repo_a1, repo_a2])
        await session.flush()

        snap_a1 = RepositorySnapshot(
            id="snap-a1-broken",
            repository_id="b7hf-a1",
            owner_id=user_a,
            commit_sha="sha-broken",
            snapshot_tag="commit:sha-broken",
            object_key=f"repomind/snapshots/{user_a}/b7hf-a1/broken.zip",
            checksum_sha256="deadbeef",
            archive_size_bytes=50,
            status="completed",
        )
        snap_a2 = RepositorySnapshot(
            id="snap-a2-other",
            repository_id="b7hf-a2",
            owner_id=user_a,
            commit_sha="sha-other",
            snapshot_tag="commit:sha-other",
            object_key="repomind/snapshots/a/2/other.zip",
            checksum_sha256="deadbeef",
            archive_size_bytes=50,
            status="completed",
        )
        session.add_all([snap_a1, snap_a2])
        await session.commit()

    # 7. User B cannot select or preview User A's snapshot
    res_forbidden_sel = await client.post(
        "/api/v1/repositories/b7hf-a1/snapshots/snap-a1-broken/select",
        headers=headers_b,
    )
    assert res_forbidden_sel.status_code == 403

    res_forbidden_file = await client.get(
        "/api/v1/repositories/b7hf-a1/snapshots/snap-a1-broken/files/content",
        params={"path": "app.py"},
        headers=headers_b,
    )
    assert res_forbidden_file.status_code == 403

    # 8. Snapshot belonging to another repository is rejected with 404
    res_cross_repo = await client.get(
        "/api/v1/repositories/b7hf-a1/snapshots/snap-a2-other/files/content",
        params={"path": "app.py"},
        headers=headers_a,
    )
    assert res_cross_repo.status_code == 404

    # 9. Extraction failure does not corrupt latest workspace
    ws_service = WorkspaceService()
    main_ws = ws_service.get_repository_workspace_path(user_a, "b7hf-a1")
    main_ws.mkdir(parents=True, exist_ok=True)
    (main_ws / "main.py").write_text("print('intact')\n", encoding="utf-8")

    monkeypatch.setattr(ObjectStorageService, "is_configured", property(lambda self: True))

    async def fake_corrupt_download(
        self, object_key: str, dest_path: Path, expected_sha256: str | None = None
    ):
        return False, "B2 checksum mismatch during preview download"

    monkeypatch.setattr(ObjectStorageService, "download_to_file", fake_corrupt_download)

    res_fail = await client.post(
        "/api/v1/repositories/b7hf-a1/snapshots/snap-a1-broken/select",
        headers=headers_a,
    )
    assert res_fail.status_code == 400
    assert (main_ws / "main.py").read_text(encoding="utf-8") == "print('intact')\n"
    assert not ws_service.get_snapshot_preview_workspace_path(
        user_a, "b7hf-a1", "snap-a1-broken"
    ).exists()


@pytest.mark.asyncio
async def test_active_preview_does_not_block_retention_pruning(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Covers:
    13. Existing B2 cleanup and retention behavior remains safe, and active
    historical preview selection does not permanently protect old snapshots.
    """
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(repositories_ep, "workspace_service", WorkspaceService())
    monkeypatch.setattr(settings, "SNAPSHOT_RETENTION_MAX_COUNT", 1)
    monkeypatch.setattr(settings, "SNAPSHOT_RETENTION_MAX_AGE_DAYS", 0)

    user_id, _ = await _register_and_login(
        client, "b7hf_ret@repomind.ai", "B7HF Retention"
    )

    ws_service = WorkspaceService()
    preview_dir = ws_service.get_snapshot_preview_workspace_path(
        user_id, "b7hf-ret-repo", "snap-old-preview"
    )
    preview_dir.mkdir(parents=True, exist_ok=True)
    (preview_dir / "old.py").write_text("# old\n", encoding="utf-8")

    deleted_keys: list[str] = []

    async def fake_delete_object(self, object_key: str):
        deleted_keys.append(object_key)
        return True

    monkeypatch.setattr(ObjectStorageService, "is_configured", property(lambda self: True))
    monkeypatch.setattr(ObjectStorageService, "delete_object", fake_delete_object)

    t_old = datetime.now(timezone.utc) - timedelta(days=10)
    t_new = datetime.now(timezone.utc) - timedelta(hours=1)

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="b7hf-ret-repo",
            owner_id=user_id,
            name="RetRepo",
            owner="ret",
            repository_url="https://github.com/ret/repo",
            source_type="github_public",
            current_commit_sha="sha-new",
            active_snapshot_id="snap-old-preview",
            status="completed",
        )
        session.add(repo)
        await session.flush()

        s_old = RepositorySnapshot(
            id="snap-old-preview",
            repository_id=repo.id,
            owner_id=user_id,
            commit_sha="sha-old",
            snapshot_tag="commit:sha-old",
            object_key=f"repomind/snapshots/{user_id}/b7hf-ret-repo/old.zip",
            archive_size_bytes=100,
            status="completed",
            completed_at=t_old,
            created_at=t_old,
        )
        s_new = RepositorySnapshot(
            id="snap-new-latest",
            repository_id=repo.id,
            owner_id=user_id,
            commit_sha="sha-new",
            snapshot_tag="commit:sha-new",
            object_key=f"repomind/snapshots/{user_id}/b7hf-ret-repo/new.zip",
            archive_size_bytes=120,
            status="completed",
            completed_at=t_new,
            created_at=t_new,
        )
        session.add_all([s_old, s_new])
        await session.commit()

        history = SnapshotHistoryService()
        result = await history.prune_snapshots(
            session, user_id, repo.id, ws_service, dry_run=False
        )
        assert "snap-old-preview" in result["deleted_snapshot_ids"]
        assert "snap-new-latest" not in result["deleted_snapshot_ids"]
        assert deleted_keys == [f"repomind/snapshots/{user_id}/b7hf-ret-repo/old.zip"]

        refreshed_repo = (
            await session.execute(select(Repository).where(Repository.id == repo.id))
        ).scalar_one()
        assert refreshed_repo.active_snapshot_id is None
        assert not preview_dir.exists()
