import uuid
from datetime import datetime, timedelta, timezone
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ingestion_job import RepositoryIngestionJob
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile


async def _register_and_login(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Perf Tester", "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me_res = await client.get("/api/v1/auth/me", headers=headers)
    user_id = me_res.json()["id"]
    return user_id, headers


@pytest.mark.asyncio
async def test_overview_max_depth_tree_filters_in_sql_and_marks_boundary_children(
    client: AsyncClient,
    db_session: AsyncSession,
):
    user_id, auth_headers = await _register_and_login(client, "b11-owner@repomind.ai")
    _, other_headers = await _register_and_login(client, "b11-other@repomind.ai")

    repo_id = str(uuid.uuid4())
    repo = Repository(
        id=repo_id,
        owner_id=user_id,
        name="perf-repo",
        owner="tester",
        repository_url="https://github.com/tester/perf-repo",
        file_count=5,
        folder_count=3,
    )
    db_session.add(repo)

    db_session.add_all([
        RepositoryFile(repository_id=repo_id, path="README.md", name="README.md", file_type="file", size_bytes=100),
        RepositoryFile(repository_id=repo_id, path="src", name="src", file_type="folder"),
        RepositoryFile(repository_id=repo_id, path="src/app.py", name="app.py", file_type="file", size_bytes=200),
        RepositoryFile(repository_id=repo_id, path="src/deep", name="deep", file_type="folder"),
        RepositoryFile(repository_id=repo_id, path="src/deep/nested.py", name="nested.py", file_type="file", size_bytes=300),
        RepositoryFile(repository_id=repo_id, path="docs", name="docs", file_type="folder"),
        RepositoryFile(repository_id=repo_id, path="docs/index.md", name="index.md", file_type="file", size_bytes=50),
    ])

    now = datetime.now(timezone.utc)
    older_job = RepositoryIngestionJob(
        repository_id=repo_id,
        status="completed",
        created_at=now - timedelta(hours=2),
    )
    newer_job = RepositoryIngestionJob(
        repository_id=repo_id,
        status="completed",
        created_at=now,
    )
    db_session.add_all([older_job, newer_job])
    await db_session.commit()

    # 1. File tree with max_depth=2 should exclude depth-3 nested.py but mark src/deep as has_children=True
    tree_res = await client.get(
        f"/api/v1/repositories/{repo_id}/files?max_depth=2",
        headers=auth_headers,
    )
    assert tree_res.status_code == 200
    tree = tree_res.json()
    by_name = {node["name"]: node for node in tree}
    assert "README.md" in by_name
    assert "src" in by_name
    assert "docs" in by_name

    src_children = {child["name"]: child for child in by_name["src"]["children"]}
    assert "app.py" in src_children
    assert "deep" in src_children
    assert src_children["deep"]["has_children"] is True
    assert src_children["deep"]["children"] == []

    # 2. Overview endpoint returns the latest ingestion job and accurate counts
    ov_res = await client.get(
        f"/api/v1/repositories/{repo_id}/overview",
        headers=auth_headers,
    )
    assert ov_res.status_code == 200
    ov_data = ov_res.json()
    assert ov_data["file_count"] == 5
    assert ov_data["folder_count"] == 3
    assert ov_data["latest_job"]["id"] == newer_job.id

    # 3. Tenant isolation preserved on both endpoints
    assert (await client.get(f"/api/v1/repositories/{repo_id}/overview", headers=other_headers)).status_code == 403
    assert (await client.get(f"/api/v1/repositories/{repo_id}/files?max_depth=2", headers=other_headers)).status_code == 403
