import hashlib
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

import pytest
from httpx import AsyncClient

from app.api.v1.endpoints import repositories as repositories_ep
from app.core.config import settings
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.repository_snapshot import RepositorySnapshot
from app.services.storage_service import ObjectStorageService
from app.services.workspace_service import WorkspaceService
from tests.conftest import TestingSessionLocal


def _build_zip_bytes(files: Dict[str, str]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            zf.writestr(path, content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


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
async def test_a1_nested_paths_similar_names_and_lazy_directory_tree(
    client: AsyncClient,
):
    owner_id, headers = await _register_and_login(
        client, "a1_tree@repomind.ai", "A1 Tree Owner"
    )
    _, other_headers = await _register_and_login(
        client, "a1_other@repomind.ai", "A1 Other User"
    )

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="a1-repo-tree",
            owner_id=owner_id,
            name="A1TreeRepo",
            owner="a1",
            repository_url="https://github.com/a1/tree",
            source_type="zip_upload",
            default_branch="main",
            visibility="private",
            status="completed",
        )
        session.add(repo)
        # Deliberately omit explicit folder rows for "src/utils" to verify synthetic ancestor creation,
        # and include similarly named siblings ("src/utils.ts", "src/utils/index.ts", "src/utils-extra/helper.ts").
        session.add_all(
            [
                RepositoryFile(
                    repository_id=repo.id,
                    path="README.md",
                    name="README.md",
                    extension=".md",
                    file_type="file",
                    size_bytes=42,
                    is_binary=False,
                    language="Markdown",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="src",
                    name="src",
                    extension="",
                    file_type="folder",
                    size_bytes=0,
                    is_binary=False,
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="src/utils.ts",
                    name="utils.ts",
                    extension=".ts",
                    file_type="file",
                    size_bytes=100,
                    is_binary=False,
                    language="TypeScript",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="src/utils/index.ts",
                    name="index.ts",
                    extension=".ts",
                    file_type="file",
                    size_bytes=120,
                    is_binary=False,
                    language="TypeScript",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="src/utils/nested/deep.ts",
                    name="deep.ts",
                    extension=".ts",
                    file_type="file",
                    size_bytes=80,
                    is_binary=False,
                    language="TypeScript",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="src/utils-extra/helper.ts",
                    name="helper.ts",
                    extension=".ts",
                    file_type="file",
                    size_bytes=90,
                    is_binary=False,
                    language="TypeScript",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="empty_dir",
                    name="empty_dir",
                    extension="",
                    file_type="folder",
                    size_bytes=0,
                    is_binary=False,
                ),
            ]
        )
        await session.commit()

    # 1. Lazy root listing (parent_path="") returns only top-level entries
    root_res = await client.get(
        "/api/v1/repositories/a1-repo-tree/files?parent_path=",
        headers=headers,
    )
    assert root_res.status_code == 200
    root_nodes = root_res.json()
    assert [n["path"] for n in root_nodes] == ["empty_dir", "src", "README.md"]
    src_node = next(n for n in root_nodes if n["path"] == "src")
    empty_node = next(n for n in root_nodes if n["path"] == "empty_dir")
    assert src_node["has_children"] is True
    assert src_node["children"] is None
    assert empty_node["has_children"] is False

    # 2. Lazy child listing for "src/utils" does NOT include "src/utils-extra" or "src/utils.ts"
    utils_res = await client.get(
        "/api/v1/repositories/a1-repo-tree/files?parent_path=src/utils",
        headers=headers,
    )
    assert utils_res.status_code == 200
    utils_nodes = utils_res.json()
    assert [n["path"] for n in utils_nodes] == [
        "src/utils/nested",
        "src/utils/index.ts",
    ]
    assert utils_nodes[0]["has_children"] is True

    # 3. Path traversal in parent_path is rejected
    bad_parent_res = await client.get(
        "/api/v1/repositories/a1-repo-tree/files?parent_path=../../etc",
        headers=headers,
    )
    assert bad_parent_res.status_code == 400

    # 4. Search returns pruned tree with matching nested file
    search_res = await client.get(
        "/api/v1/repositories/a1-repo-tree/files?search=deep.ts",
        headers=headers,
    )
    assert search_res.status_code == 200
    search_tree = search_res.json()
    assert len(search_tree) == 1
    assert search_tree[0]["path"] == "src"
    assert search_tree[0]["children"][0]["path"] == "src/utils"
    assert search_tree[0]["children"][0]["children"][0]["path"] == "src/utils/nested"
    assert (
        search_tree[0]["children"][0]["children"][0]["children"][0]["path"]
        == "src/utils/nested/deep.ts"
    )

    # 5. Tenant ownership is enforced on /files
    forb_res = await client.get(
        "/api/v1/repositories/a1-repo-tree/files?parent_path=src",
        headers=other_headers,
    )
    assert forb_res.status_code == 403


@pytest.mark.asyncio
async def test_a1_large_files_missing_files_and_historical_snapshot_isolation(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "STORAGE_DIR", str(tmp_path / "storage"))
    ws = WorkspaceService()
    monkeypatch.setattr(repositories_ep, "workspace_service", ws)

    owner_id, headers = await _register_and_login(
        client, "a1_files@repomind.ai", "A1 Files Owner"
    )

    ws_dir = ws.get_repository_workspace_path(owner_id, "a1-repo-files")
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "nested").mkdir(parents=True, exist_ok=True)

    # Large file (> 5,000 lines)
    large_lines_content = "\n".join(f"line_{i} = {i}" for i in range(1, 6201))
    (ws_dir / "nested" / "many_lines.py").write_text(
        large_lines_content, encoding="utf-8"
    )

    # Large file (> 512 KB)
    large_bytes_content = ("x" * 1024 + "\n") * 600
    (ws_dir / "nested" / "huge_bytes.txt").write_text(
        large_bytes_content, encoding="utf-8"
    )

    # Latest-only file (does not exist in historical snapshot)
    (ws_dir / "latest_only.py").write_text("print('latest')\n", encoding="utf-8")

    zip_v1, sha_v1 = _build_zip_bytes(
        {
            "nested/many_lines.py": "print('historical v1')\n",
        }
    )
    object_key_v1 = f"repomind/snapshots/{owner_id}/a1-repo-files/v1.zip"

    monkeypatch.setattr(ObjectStorageService, "is_configured", property(lambda self: True))

    async def fake_download(self, object_key: str, dest_path: Path, expected_sha256: str | None = None):
        if object_key != object_key_v1:
            return False, "not found"
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(zip_v1)
        return True, None

    monkeypatch.setattr(ObjectStorageService, "download_to_file", fake_download)

    async with TestingSessionLocal() as session:
        repo = Repository(
            id="a1-repo-files",
            owner_id=owner_id,
            name="A1FilesRepo",
            owner="a1",
            repository_url="https://github.com/a1/files",
            source_type="zip_upload",
            default_branch="main",
            current_commit_sha="v2sha",
            visibility="private",
            status="completed",
        )
        session.add(repo)
        session.add_all(
            [
                RepositoryFile(
                    repository_id=repo.id,
                    path="nested/many_lines.py",
                    name="many_lines.py",
                    extension=".py",
                    file_type="file",
                    size_bytes=len(large_lines_content),
                    is_binary=False,
                    language="Python",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="nested/huge_bytes.txt",
                    name="huge_bytes.txt",
                    extension=".txt",
                    file_type="file",
                    size_bytes=len(large_bytes_content),
                    is_binary=False,
                    language="Text",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="nested/deleted_from_disk.py",
                    name="deleted_from_disk.py",
                    extension=".py",
                    file_type="file",
                    size_bytes=50,
                    is_binary=False,
                    language="Python",
                ),
                RepositoryFile(
                    repository_id=repo.id,
                    path="latest_only.py",
                    name="latest_only.py",
                    extension=".py",
                    file_type="file",
                    size_bytes=16,
                    is_binary=False,
                    language="Python",
                ),
                RepositorySnapshot(
                    id="snap-a1-v1",
                    repository_id=repo.id,
                    owner_id=owner_id,
                    commit_sha="v1sha",
                    snapshot_tag="v1",
                    storage_provider="b2",
                    object_key=object_key_v1,
                    checksum_sha256=sha_v1,
                    archive_size_bytes=len(zip_v1),
                    source_size_bytes=25,
                    file_count=1,
                    status="completed",
                    completed_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await session.commit()

    # 1. Line-count truncation at 5,000 lines
    lines_res = await client.get(
        "/api/v1/repositories/a1-repo-files/files/content?path=nested/many_lines.py",
        headers=headers,
    )
    assert lines_res.status_code == 200
    lines_data = lines_res.json()
    assert lines_data["is_truncated"] is True
    assert lines_data["line_count"] == 5000

    # 2. Byte-size truncation at 512 KB
    bytes_res = await client.get(
        "/api/v1/repositories/a1-repo-files/files/content?path=nested/huge_bytes.txt",
        headers=headers,
    )
    assert bytes_res.status_code == 200
    bytes_data = bytes_res.json()
    assert bytes_data["is_truncated"] is True
    assert len(bytes_data["content"].encode("utf-8")) <= 512 * 1024

    # 3. Indexed file missing from disk (and no chunks/GitHub) returns source_available=False
    missing_disk_res = await client.get(
        "/api/v1/repositories/a1-repo-files/files/content?path=nested/deleted_from_disk.py",
        headers=headers,
    )
    assert missing_disk_res.status_code == 200
    missing_disk_data = missing_disk_res.json()
    assert missing_disk_data["source_available"] is False
    assert missing_disk_data["content"] == ""

    # 4. Completely unknown file returns 404
    unknown_res = await client.get(
        "/api/v1/repositories/a1-repo-files/files/content?path=does/not/exist.py",
        headers=headers,
    )
    assert unknown_res.status_code == 404

    # 5. Historical snapshot preview uses isolated workspace and never falls back to latest
    hist_res = await client.get(
        "/api/v1/repositories/a1-repo-files/snapshots/snap-a1-v1/files/content?path=nested/many_lines.py",
        headers=headers,
    )
    assert hist_res.status_code == 200
    assert hist_res.json()["content"] == "print('historical v1')\n"
    assert hist_res.json()["snapshot_context"] == "historical_preview"

    hist_missing_res = await client.get(
        "/api/v1/repositories/a1-repo-files/snapshots/snap-a1-v1/files/content?path=latest_only.py",
        headers=headers,
    )
    assert hist_missing_res.status_code == 404
