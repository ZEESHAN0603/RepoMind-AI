import io
import zipfile
import pytest
from httpx import AsyncClient


async def get_auth_token(client: AsyncClient, email: str, name: str = "Update Tester") -> str:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": name, "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    return login_res.json()["access_token"]


@pytest.mark.asyncio
async def test_update_intelligence_endpoints_end_to_end(client: AsyncClient):
    token = await get_auth_token(client, "updater@repomind.ai")
    auth_headers = {"Authorization": f"Bearer {token}"}

    # 1. Create a test repository
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.md", "# Test Update Repo\n")
        zf.writestr(
            "app/service.py",
            """def calculate(a: int, b: int) -> int:
    return a + b
""",
        )
    zip_buffer.seek(0)

    upload_res = await client.post(
        "/api/v1/repositories/upload",
        headers=auth_headers,
        files={"file": ("update_test_repo.zip", zip_buffer.getvalue(), "application/zip")},
        data={"name": "Update Test Repo"},
    )
    assert upload_res.status_code == 201
    repo_id = upload_res.json()["id"]

    # 2. Query empty update history
    hist_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history",
        headers=auth_headers,
    )
    assert hist_res.status_code == 200
    hist_data = hist_res.json()
    assert hist_data["repository_id"] == repo_id
    assert hist_data["total_runs"] == 0

    # 3. Trigger update analysis
    analyze_res = await client.post(
        f"/api/v1/repositories/{repo_id}/updates/analyze",
        headers=auth_headers,
        json={"include_ai_summary": True},
    )
    assert analyze_res.status_code == 201
    run_data = analyze_res.json()
    assert "id" in run_data
    update_run_id = run_data["id"]

    # 4. Fetch update run details
    detail_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/{update_run_id}",
        headers=auth_headers,
    )
    assert detail_res.status_code == 200
    detail_data = detail_res.json()
    assert detail_data["id"] == update_run_id
    assert "stats" in detail_data
    assert "impact_metrics" in detail_data

    # 5. Fetch changed files
    files_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/{update_run_id}/files",
        headers=auth_headers,
    )
    assert files_res.status_code == 200
    assert isinstance(files_res.json(), list)

    # 6. Fetch changed symbols
    symbols_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/{update_run_id}/symbols",
        headers=auth_headers,
    )
    assert symbols_res.status_code == 200
    assert isinstance(symbols_res.json(), list)

    # 7. Fetch impact records
    impact_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/{update_run_id}/impact",
        headers=auth_headers,
    )
    assert impact_res.status_code == 200
    assert isinstance(impact_res.json(), list)

    # 8. Fetch impact graph
    graph_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/{update_run_id}/graph",
        headers=auth_headers,
    )
    assert graph_res.status_code == 200
    graph_data = graph_res.json()
    assert "nodes" in graph_data
    assert "edges" in graph_data

    # 9. Test ad-hoc compare endpoint
    compare_res = await client.post(
        f"/api/v1/repositories/{repo_id}/updates/compare",
        headers=auth_headers,
        json={"target_commit_sha": "a1b2c3d", "include_ai_summary": False},
    )
    assert compare_res.status_code == 200
    comp_data = compare_res.json()
    assert comp_data["target_commit_sha"] == "a1b2c3d"

    # 10. Authorization check: other user cannot access repo update history
    other_token = await get_auth_token(client, "intruder@repomind.ai", "Intruder")
    forbidden_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert forbidden_res.status_code == 403


@pytest.mark.asyncio
async def test_github_commit_history_pagination_and_error_handling(client: AsyncClient):
    from unittest.mock import AsyncMock, patch

    token = await get_auth_token(client, "gh_history@repomind.ai")
    auth_headers = {"Authorization": f"Bearer {token}"}

    # Create a GitHub-backed repository via mocked GitHub metadata
    with patch("app.services.github_service.GitHubService.get_repository_metadata", new_callable=AsyncMock) as mock_meta, \
         patch("app.services.github_service.GitHubService.get_repository_branches", new_callable=AsyncMock) as mock_branches, \
         patch("app.services.github_service.GitHubService.get_latest_commit_sha", new_callable=AsyncMock) as mock_sha, \
         patch("app.api.v1.endpoints.repositories.BackgroundTasks.add_task"):
        mock_meta.return_value = {
            "name": "sample-repo",
            "owner": "acme",
            "full_name": "acme/sample-repo",
            "default_branch": "main",
            "visibility": "public",
            "is_private": False,
            "is_archived": False,
            "description": "Sample",
            "size_kb": 100,
            "html_url": "https://github.com/acme/sample-repo",
        }
        mock_branches.return_value = [{"name": "main", "commit_sha": "sha1111111111111"}]
        mock_sha.return_value = "sha1111111111111"

        create_res = await client.post(
            "/api/v1/repositories",
            headers=auth_headers,
            json={"repository_url": "https://github.com/acme/sample-repo", "branch": "main"},
        )
        assert create_res.status_code == 201
        repo_id = create_res.json()["id"]

    # Mock paginated GitHub commits
    with patch("app.services.update_service.GitHubService.list_recent_commits", new_callable=AsyncMock) as mock_list:
        mock_list.return_value = [
            {
                "sha": "sha2222222222222",
                "short_sha": "sha2222",
                "message": "feat: add second commit",
                "author_name": "Alice",
                "author_email": "alice@example.com",
                "author_date": "2026-12-05T10:00:00Z",
                "html_url": "https://github.com/acme/sample-repo/commit/sha2222222222222",
            },
            {
                "sha": "sha1111111111111",
                "short_sha": "sha1111",
                "message": "chore: initial commit",
                "author_name": "Bob",
                "author_email": "bob@example.com",
                "author_date": "2026-12-04T10:00:00Z",
                "html_url": "https://github.com/acme/sample-repo/commit/sha1111111111111",
            },
        ]

        hist_res = await client.get(
            f"/api/v1/repositories/{repo_id}/updates/history?page=1&per_page=2",
            headers=auth_headers,
        )
        assert hist_res.status_code == 200
        data = hist_res.json()
        assert len(data["commit_history"]) == 2
        assert data["commit_history"][0]["sha"] == "sha2222222222222"
        assert data["latest_remote_sha"] == "sha2222222222222"
        assert data["has_more_commits"] is True
        assert data["commit_history_page"] == 1
        assert data["commit_history_per_page"] == 2

    # Mock GitHub API failure -> graceful degradation
    with patch("app.services.update_service.GitHubService.list_recent_commits", new_callable=AsyncMock) as mock_err:
        mock_err.side_effect = RuntimeError("GitHub rate limit exceeded")
        err_res = await client.get(
            f"/api/v1/repositories/{repo_id}/updates/history",
            headers=auth_headers,
        )
        assert err_res.status_code == 200
        err_data = err_res.json()
        assert err_data["remote_check_failed"] is True
        assert "rate limit" in (err_data["remote_check_error"] or "").lower()

