import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_fresh_user_starts_with_clean_empty_isolated_workspace(
    client: AsyncClient,
):
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Fresh User A", "email": "fresh-a@repomind.ai", "password": "Password123!"},
    )
    login_a = await client.post(
        "/api/v1/auth/login",
        json={"email": "fresh-a@repomind.ai", "password": "Password123!"},
    )
    headers_a = {"Authorization": f"Bearer {login_a.json()['access_token']}"}

    # Fresh user has 0 repositories (no demo/seed repositories)
    repos_res = await client.get("/api/v1/repositories", headers=headers_a)
    assert repos_res.status_code == 200
    assert repos_res.json() == []

    # Fresh user has 0 usage
    usage_res = await client.get("/api/v1/users/me/usage", headers=headers_a)
    assert usage_res.status_code == 200
    usage = usage_res.json()["usage"]
    assert usage["repository_count"] == 0
    assert usage["snapshot_count"] == 0
    assert usage["stored_bytes"] == 0
