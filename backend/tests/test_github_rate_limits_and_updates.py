from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
import pytest
from httpx import AsyncClient

from app.core.crypto import encrypt_secret
from app.core.exceptions import AppException, ForbiddenException, NotFoundException, UnauthorizedException
from app.models.github_connection import GitHubConnection
from app.models.repository import Repository
from app.models.repository_update_run import RepositoryUpdateRun
from app.models.repository_version import RepositoryVersion
from app.services.github_service import GitHubService
from tests.conftest import TestingSessionLocal


async def _register_and_login(client: AsyncClient, email: str, name: str) -> Dict[str, str]:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": name, "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    token = login_res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_github_service_distinguishes_rate_limits_permissions_and_retries(monkeypatch):
    GitHubService.clear_cache()

    def _make_response(status_code: int, headers: Dict[str, str], json_body: Any = None):
        req = httpx.Request("GET", "https://api.github.com/repos/org/repo/commits")
        return httpx.Response(status_code=status_code, headers=headers, json=json_body or {}, request=req)

    # 1. Primary rate limit -> 429 GITHUB_RATE_LIMITED with reset_at & retry_after_seconds (no retry loop!)
    calls = {"count": 0}

    class MockClientPrimary:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            reset_ts = str(int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()))
            return _make_response(
                403,
                {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "0", "x-ratelimit-reset": reset_ts},
                {"message": "API rate limit exceeded"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClientPrimary)
    with pytest.raises(AppException) as exc_info:
        await GitHubService.list_recent_commits("org", "repo", access_token="ghs_tok")
    assert exc_info.value.code == "GITHUB_RATE_LIMITED"
    assert exc_info.value.status_code == 429
    assert exc_info.value.details["retry_after_seconds"] >= 1
    assert calls["count"] == 1  # Never retried rate-limited call in a loop

    # 2. Secondary rate limit -> 403/429 with Retry-After
    GitHubService.clear_cache()
    calls["count"] = 0

    class MockClientSecondary:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            return _make_response(
                403,
                {"x-ratelimit-remaining": "4999", "retry-after": "45"},
                {"message": "You have exceeded a secondary rate limit."},
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClientSecondary)
    with pytest.raises(AppException) as sec_exc:
        await GitHubService.list_recent_commits("org", "repo", access_token="ghs_tok")
    assert sec_exc.value.code == "GITHUB_SECONDARY_RATE_LIMITED"
    assert sec_exc.value.details["retry_after_seconds"] == 45
    assert calls["count"] == 1

    # 3. Non-rate-limit 403 -> ForbiddenException without retry
    GitHubService.clear_cache()
    calls["count"] = 0

    class MockClientForbidden:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            return _make_response(
                403,
                {"x-ratelimit-remaining": "4999"},
                {"message": "Resource not accessible by integration"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClientForbidden)
    with pytest.raises(ForbiddenException):
        await GitHubService.list_recent_commits("org", "repo", access_token="ghs_tok")
    assert calls["count"] == 1

    # 4. 401 -> UnauthorizedException without falling back to unauthenticated
    GitHubService.clear_cache()

    class MockClient401:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            return _make_response(401, {}, {"message": "Bad credentials"})

    monkeypatch.setattr(httpx, "AsyncClient", MockClient401)
    with pytest.raises(UnauthorizedException):
        await GitHubService.get_commit_details("org", "repo", "abc123", access_token="ghs_expired")

    # 5. Transient 502 recovers with retry + response is cached
    GitHubService.clear_cache()
    calls["count"] = 0

    class MockClientTransient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            if calls["count"] == 1:
                return _make_response(502, {}, {"message": "Bad Gateway"})
            return _make_response(
                200,
                {},
                [
                    {
                        "sha": "1111222233334444555566667777888899990000",
                        "commit": {"message": "ok", "author": {"name": "A", "date": "2026-12-08T00:00:00Z"}},
                        "html_url": "https://github.com/org/repo/commit/11112222",
                    }
                ],
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClientTransient)
    res1 = await GitHubService.list_recent_commits("org", "repo", access_token="ghs_tok")
    res2 = await GitHubService.list_recent_commits("org", "repo", access_token="ghs_tok")
    assert len(res1) == 1
    assert res1 == res2
    assert calls["count"] == 2  # 1 failure + 1 success; 2nd call hit cache!


@pytest.mark.asyncio
async def test_updates_preserves_historical_github_commits_when_rate_limited_and_separates_standalone(
    client: AsyncClient, monkeypatch
):
    GitHubService.clear_cache()
    headers = await _register_and_login(client, "timeline@repomind.ai", "Timeline User")
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    # Create GitHub repo with historical analyzed GitHub commit + standalone snapshot run
    async with TestingSessionLocal() as session:
        repo = Repository(
            owner_id=user_id,
            name="PromptWar",
            owner="ZEESHAN0603",
            repository_url="https://github.com/ZEESHAN0603/PromptWar",
            source_type="github_public",
            default_branch="main",
            current_commit_sha="aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
            visibility="public",
            status="completed",
        )
        session.add(repo)
        await session.flush()

        gh_ver = RepositoryVersion(
            repository_id=repo.id,
            version_tag="commit:aaaa111",
            commit_sha="aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
            commit_message="feat: typescript migration",
            author_name="Zeeshan",
            source_type="github_commit",
        )
        snap_ver = RepositoryVersion(
            repository_id=repo.id,
            version_tag="snapshot:20261208",
            commit_sha=None,
            source_type="snapshot",
        )
        session.add_all([gh_ver, snap_ver])
        await session.flush()

        run_gh = RepositoryUpdateRun(
            repository_id=repo.id,
            target_version_id=gh_ver.id,
            target_commit_sha="aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
            status="completed",
            total_files_changed=3,
            total_symbols_changed=5,
            total_additions=20,
            total_deletions=4,
            ai_summary_status="completed",
        )
        run_standalone = RepositoryUpdateRun(
            repository_id=repo.id,
            target_version_id=snap_ver.id,
            target_commit_sha=None,
            status="completed",
            total_files_changed=1,
            total_symbols_changed=0,
            total_additions=2,
            total_deletions=1,
            ai_summary_status="pending",
        )
        session.add_all([run_gh, run_standalone])
        await session.commit()
        repo_id = repo.id

    async def mock_rate_limited(*args, **kwargs):
        raise AppException(
            message="Unauthenticated GitHub API rate limit exceeded. Try again in ~12 min.",
            status_code=429,
            code="GITHUB_RATE_LIMITED",
            details={"retry_after_seconds": 720, "reset_at": "2026-12-08T13:00:00+00:00"},
        )

    monkeypatch.setattr(GitHubService, "list_recent_commits", mock_rate_limited)

    res = await client.get(f"/api/v1/repositories/{repo_id}/updates/history", headers=headers)
    assert res.status_code == 200
    body = res.json()

    assert body["remote_check_failed"] is True
    assert body["remote_retry_after_seconds"] == 720
    assert body["remote_reset_at"] == "2026-12-08T13:00:00+00:00"
    assert len(body["update_runs"]) == 2

    gh_runs = [r for r in body["update_runs"] if r["is_github_commit"]]
    standalone_runs = [r for r in body["update_runs"] if not r["is_github_commit"]]
    assert len(gh_runs) == 1
    assert gh_runs[0]["commit_html_url"] == "https://github.com/ZEESHAN0603/PromptWar/commit/aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
    assert len(standalone_runs) == 1
    assert standalone_runs[0]["commit_html_url"] is None
