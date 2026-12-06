import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_repository_crud(client: AsyncClient):
    # Register and login user
    await client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Repo Owner",
            "email": "repoowner@repomind.ai",
            "password": "Password123!",
        },
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "repoowner@repomind.ai", "password": "Password123!"},
    )
    token = login_res.json()["access_token"]
    auth_headers = {"Authorization": f"Bearer {token}"}

    # 1. Connect repository
    create_res = await client.post(
        "/api/v1/repositories",
        json={
            "name": "fastapi",
            "owner": "tiangolo",
            "repository_url": "https://github.com/tiangolo/fastapi",
            "source_type": "github_public",
            "default_branch": "master",
            "visibility": "public",
        },
        headers=auth_headers,
    )
    assert create_res.status_code == 201
    repo_data = create_res.json()
    assert repo_data["name"] == "fastapi"
    assert repo_data["status"] == "connected"
    repo_id = repo_data["id"]

    # 2. List repositories
    list_res = await client.get("/api/v1/repositories", headers=auth_headers)
    assert list_res.status_code == 200
    repos = list_res.json()
    assert len(repos) >= 1
    assert any(r["id"] == repo_id for r in repos)

    # 3. Get repository by ID
    get_res = await client.get(f"/api/v1/repositories/{repo_id}", headers=auth_headers)
    assert get_res.status_code == 200
    assert get_res.json()["name"] == "fastapi"

    # 4. Delete repository
    del_res = await client.delete(f"/api/v1/repositories/{repo_id}", headers=auth_headers)
    assert del_res.status_code == 200
    assert del_res.json()["message"] == "Repository successfully deleted"

    # 5. Verify deletion
    verify_res = await client.get(f"/api/v1/repositories/{repo_id}", headers=auth_headers)
    assert verify_res.status_code == 404


@pytest.mark.asyncio
async def test_repository_file_content_endpoint(client: AsyncClient, db_session, tmp_path, monkeypatch):
    """Verifies file content retrieval, symbol/import inclusion, binary safety, traversal blocking, and chunk fallback."""
    from app.api.v1.endpoints import repositories as repo_endpoints
    from app.models.code_chunk import CodeChunk
    from app.models.code_import_export import CodeImportExport
    from app.models.code_symbol import CodeSymbol
    from app.models.repository import Repository
    from app.models.repository_file import RepositoryFile
    from app.services.workspace_service import WorkspaceService

    # Isolate workspace storage to tmp_path
    test_ws = WorkspaceService(base_storage_dir=str(tmp_path))
    monkeypatch.setattr(repo_endpoints, "workspace_service", test_ws)

    # Register & login owner
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Explorer User", "email": "explorer@repomind.ai", "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "explorer@repomind.ai", "password": "Password123!"},
    )
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    # Register another user for isolation check
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Other User", "email": "other_exp@repomind.ai", "password": "Password123!"},
    )
    other_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "other_exp@repomind.ai", "password": "Password123!"},
    )
    other_headers = {"Authorization": f"Bearer {other_login.json()['access_token']}"}

    repo = Repository(
        id="repo-exp-1",
        owner_id=user_id,
        name="exp-repo",
        owner="explorer",
        repository_url="https://github.com/explorer/exp-repo",
        source_type="github_public",
        status="completed",
    )
    db_session.add(repo)
    await db_session.flush()

    f_py = RepositoryFile(
        id="f-py-1",
        repository_id="repo-exp-1",
        path="app/main.py",
        name="main.py",
        extension=".py",
        file_type="file",
        size_bytes=42,
        is_binary=False,
        language="Python",
    )
    f_bin = RepositoryFile(
        id="f-bin-1",
        repository_id="repo-exp-1",
        path="assets/logo.png",
        name="logo.png",
        extension=".png",
        file_type="file",
        size_bytes=128,
        is_binary=True,
        language=None,
    )
    f_chunk_only = RepositoryFile(
        id="f-chunk-1",
        repository_id="repo-exp-1",
        path="app/fallback.py",
        name="fallback.py",
        extension=".py",
        file_type="file",
        size_bytes=30,
        is_binary=False,
        language="Python",
    )
    db_session.add_all([f_py, f_bin, f_chunk_only])
    await db_session.flush()

    db_session.add(
        CodeSymbol(
            repository_id="repo-exp-1",
            file_id="f-py-1",
            name="hello_world",
            symbol_type="function",
            start_line=1,
            end_line=2,
            signature="def hello_world() -> str",
        )
    )
    db_session.add(
        CodeImportExport(
            repository_id="repo-exp-1",
            file_id="f-py-1",
            statement_type="import",
            source_module="fastapi",
            line_number=1,
        )
    )
    db_session.add(
        CodeChunk(
            repository_id="repo-exp-1",
            file_id="f-chunk-1",
            chunk_index=0,
            content="def fallback_fn():\n    return 42",
            start_line=1,
            end_line=2,
            token_count=8,
            embedding_json="[]",
        )
    )
    await db_session.commit()

    # Write app/main.py to tmp workspace
    ws_dir = test_ws.prepare_repository_workspace(user_id, "repo-exp-1")
    (ws_dir / "app").mkdir(parents=True, exist_ok=True)
    (ws_dir / "app" / "main.py").write_text("def hello_world():\n    return 'hi'\n", encoding="utf-8")

    # 1. Valid file content
    res = await client.get("/api/v1/repositories/repo-exp-1/files/content?path=app/main.py", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["source_available"] is True
    assert "def hello_world():" in body["content"]
    assert len(body["symbols"]) == 1
    assert body["symbols"][0]["name"] == "hello_world"
    assert "fastapi" in body["imports"]

    # 2. Binary file
    bin_res = await client.get("/api/v1/repositories/repo-exp-1/files/content?path=assets/logo.png", headers=headers)
    assert bin_res.status_code == 200
    assert bin_res.json()["is_binary"] is True
    assert bin_res.json()["content"] == ""

    # 3. Path traversal blocked
    trav_res = await client.get("/api/v1/repositories/repo-exp-1/files/content?path=../../secret.txt", headers=headers)
    assert trav_res.status_code == 400

    # 4. Cross-user isolation
    forb_res = await client.get("/api/v1/repositories/repo-exp-1/files/content?path=app/main.py", headers=other_headers)
    assert forb_res.status_code == 403

    # 5. Chunk fallback when disk file is absent
    fb_res = await client.get("/api/v1/repositories/repo-exp-1/files/content?path=app/fallback.py", headers=headers)
    assert fb_res.status_code == 200
    assert fb_res.json()["source_available"] is True
    assert "def fallback_fn():" in fb_res.json()["content"]

