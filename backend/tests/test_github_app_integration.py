import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.exceptions import AppException, ForbiddenException, UnauthorizedException
from app.models.github_authorized_repository import GitHubAuthorizedRepository
from app.models.github_connection import GitHubConnection
from app.services.github_app_service import GitHubAppService
from app.services.github_service import GitHubService
from tests.conftest import TestingSessionLocal


def _generate_test_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_private = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pem_public = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return pem_private, pem_public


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


def test_github_app_jwt_generation_and_verification(monkeypatch):
    priv_pem, pub_pem = _generate_test_rsa_keypair()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "123456")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem.replace("\n", "\\n"))
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "repomind-test-app")

    assert GitHubAppService.is_configured() is True
    app_jwt = GitHubAppService.generate_app_jwt()
    decoded = jwt.decode(app_jwt, pub_pem, algorithms=["RS256"])
    assert decoded["iss"] == "123456"
    assert decoded["exp"] > decoded["iat"]


@pytest.mark.asyncio
async def test_github_app_install_flow_multiuser_isolation_and_disconnect(
    client: AsyncClient, monkeypatch
):
    priv_pem, _ = _generate_test_rsa_keypair()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "999001")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "repomind-saas")

    async def mock_get_installation(installation_id: str) -> Dict[str, Any]:
        return {
            "id": int(installation_id),
            "account": {
                "id": 4242,
                "login": "acme-org",
                "type": "Organization",
                "avatar_url": "https://avatars.githubusercontent.com/u/4242",
            },
            "repository_selection": "selected",
            "permissions": {"contents": "read", "metadata": "read"},
            "suspended_at": None,
        }

    async def mock_create_token(installation_id: str):
        return (
            "ghs_test_installation_token_secret",
            datetime.now(timezone.utc) + timedelta(hours=1),
            {"repository_selection": "selected", "permissions": {"contents": "read"}},
        )

    async def mock_list_repos(token: str, max_pages: int = 10) -> List[Dict[str, Any]]:
        assert token == "ghs_test_installation_token_secret"
        return [
            {
                "github_repo_id": "101",
                "owner": "acme-org",
                "name": "private-core",
                "full_name": "acme-org/private-core",
                "html_url": "https://github.com/acme-org/private-core",
                "default_branch": "main",
                "is_private": True,
                "permissions_json": '{"pull": true}',
            },
            {
                "github_repo_id": "102",
                "owner": "acme-org",
                "name": "public-sdk",
                "full_name": "acme-org/public-sdk",
                "html_url": "https://github.com/acme-org/public-sdk",
                "default_branch": "main",
                "is_private": False,
                "permissions_json": '{"pull": true}',
            },
        ]

    monkeypatch.setattr(GitHubAppService, "get_installation_details", mock_get_installation)
    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_token)
    monkeypatch.setattr(GitHubAppService, "list_installation_repositories", mock_list_repos)

    headers_a = await _register_and_login(client, "alice@repomind.ai", "Alice")
    headers_b = await _register_and_login(client, "bob@repomind.ai", "Bob")

    # 1. User A initiates GitHub App connect
    connect_res = await client.get("/api/v1/auth/github/connect", headers=headers_a)
    assert connect_res.status_code == 200
    connect_data = connect_res.json()
    assert connect_data["mode"] == "github_app"
    assert "https://github.com/apps/repomind-saas/installations/new?state=" in connect_data["authorization_url"]
    state_a = connect_data["authorization_url"].split("state=")[1]

    # 2. User B cannot hijack User A's state token
    hijack_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_b,
        json={"installation_id": "777888", "state": state_a, "setup_action": "install"},
    )
    assert hijack_res.status_code == 403

    # 3. User A completes callback -> token never exposed in response
    cb_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "777888", "state": state_a, "setup_action": "install"},
    )
    assert cb_res.status_code == 200
    status_a = cb_res.json()
    assert status_a["is_connected"] is True
    assert status_a["auth_type"] == "github_app"
    assert status_a["connection_status"] == "connected"
    assert status_a["github_username"] == "acme-org"
    assert status_a["account_type"] == "Organization"
    assert status_a["authorized_repos_count"] == 2
    assert len(status_a["authorized_repositories"]) == 2
    assert "ghs_test_installation_token_secret" not in json.dumps(status_a)
    assert "PRIVATE KEY" not in json.dumps(status_a)

    # 4. User B remains isolated and disconnected
    status_b_res = await client.get("/api/v1/auth/github/status", headers=headers_b)
    assert status_b_res.status_code == 200
    assert status_b_res.json()["is_connected"] is False
    assert status_b_res.json()["authorized_repos_count"] == 0

    # 5. User A creates a private repo and User B cannot access its updates
    repo_res = await client.post(
        "/api/v1/repositories",
        headers=headers_a,
        json={
            "repository_url": "https://github.com/acme-org/private-core",
            "source_type": "github_private",
            "is_private": True,
        },
    )
    assert repo_res.status_code == 201
    repo_id = repo_res.json()["id"]

    cross_user_updates = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history",
        headers=headers_b,
    )
    assert cross_user_updates.status_code == 403

    # 6. User A disconnects GitHub -> credentials and authorized repos deleted
    dc_res = await client.delete("/api/v1/auth/github/disconnect", headers=headers_a)
    assert dc_res.status_code == 200
    after_dc = await client.get("/api/v1/auth/github/status", headers=headers_a)
    assert after_dc.json()["is_connected"] is False
    assert after_dc.json()["authorized_repos_count"] == 0


@pytest.mark.asyncio
async def test_expired_installation_token_auto_regenerates_and_revoked_handled(
    client: AsyncClient, monkeypatch
):
    headers = await _register_and_login(client, "refresh@repomind.ai", "Refresh User")
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    async with TestingSessionLocal() as session:
        conn = GitHubConnection(
            user_id=user_id,
            auth_type="github_app",
            installation_id="555111",
            github_username="refresh-user",
            encrypted_access_token=encrypt_secret("ghs_expired_old_token"),
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            connection_status="connected",
        )
        session.add(conn)
        await session.commit()

    # Case 1: Expired token auto-refreshes
    async def mock_refresh_token(installation_id: str):
        assert installation_id == "555111"
        return (
            "ghs_fresh_regenerated_token",
            datetime.now(timezone.utc) + timedelta(hours=1),
            {"repository_selection": "all"},
        )

    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_refresh_token)

    async with TestingSessionLocal() as session:
        resolved = await GitHubAppService.get_access_token_for_user(
            session, user_id, raise_on_error=True
        )
        assert resolved == "ghs_fresh_regenerated_token"

    # Case 2: Revoked installation (GitHub returns 403/404 via ForbiddenException)
    async def mock_revoked(installation_id: str):
        raise ForbiddenException("GitHub App installation was revoked or removed.")

    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_revoked)

    async with TestingSessionLocal() as session:
        with pytest.raises(ForbiddenException):
            await GitHubAppService.get_access_token_for_user(
                session, user_id, force_refresh=True, raise_on_error=True
            )

    status_res = await client.get("/api/v1/auth/github/status", headers=headers)
    assert status_res.json()["is_connected"] is False
    assert status_res.json()["connection_status"] == "revoked"
    assert "revoked" in (status_res.json()["last_error"] or "").lower()


@pytest.mark.asyncio
async def test_webhook_revocation_and_repo_removal(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "super-webhook-secret")
    headers = await _register_and_login(client, "webhook@repomind.ai", "Webhook User")
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    async with TestingSessionLocal() as session:
        conn = GitHubConnection(
            user_id=user_id,
            auth_type="github_app",
            installation_id="888999",
            github_username="webhook-org",
            encrypted_access_token=encrypt_secret("ghs_valid"),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            connection_status="connected",
        )
        session.add(conn)
        await session.flush()
        session.add(
            GitHubAuthorizedRepository(
                user_id=user_id,
                github_connection_id=conn.id,
                github_repo_id="301",
                owner="webhook-org",
                name="removed-repo",
                full_name="webhook-org/removed-repo",
                html_url="https://github.com/webhook-org/removed-repo",
                default_branch="main",
                is_private=True,
                synced_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    # Invalid signature rejected
    bad_res = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": "sha256=bad"},
        content=b"{}",
    )
    assert bad_res.status_code == 403

    # Valid repository removal webhook
    remove_payload = json.dumps({
        "action": "removed",
        "installation": {"id": 888999},
        "repositories_removed": [{"full_name": "webhook-org/removed-repo"}],
    }).encode("utf-8")
    sig_remove = "sha256=" + hmac.new(b"super-webhook-secret", remove_payload, hashlib.sha256).hexdigest()

    rem_res = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation_repositories", "X-Hub-Signature-256": sig_remove},
        content=remove_payload,
    )
    assert rem_res.status_code == 200

    status_after_remove = await client.get("/api/v1/auth/github/status", headers=headers)
    assert status_after_remove.json()["authorized_repos_count"] == 0

    # Valid installation deleted webhook
    del_payload = json.dumps({
        "action": "deleted",
        "installation": {"id": 888999},
    }).encode("utf-8")
    sig_del = "sha256=" + hmac.new(b"super-webhook-secret", del_payload, hashlib.sha256).hexdigest()

    del_res = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": sig_del},
        content=del_payload,
    )
    assert del_res.status_code == 200

    status_after_del = await client.get("/api/v1/auth/github/status", headers=headers)
    assert status_after_del.json()["connection_status"] == "revoked"
    assert status_after_del.json()["is_connected"] is False


@pytest.mark.asyncio
async def test_updates_private_repo_commits_diffs_and_rate_limit_errors(
    client: AsyncClient, monkeypatch
):
    headers = await _register_and_login(client, "updates@repomind.ai", "Updates User")
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    async with TestingSessionLocal() as session:
        session.add(
            GitHubConnection(
                user_id=user_id,
                auth_type="github_app",
                installation_id="444333",
                github_username="updates-org",
                encrypted_access_token=encrypt_secret("ghs_updates_token"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                connection_status="connected",
            )
        )
        await session.commit()

    repo_res = await client.post(
        "/api/v1/repositories",
        headers=headers,
        json={
            "repository_url": "https://github.com/updates-org/private-app",
            "source_type": "github_private",
            "is_private": True,
        },
    )
    assert repo_res.status_code == 201
    repo_id = repo_res.json()["id"]

    async def mock_commits(owner, repo, branch=None, limit=20, access_token=None, page=1):
        assert access_token == "ghs_updates_token"
        if page == 1:
            return [
                {
                    "sha": "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
                    "short_sha": "aaaa111",
                    "message": "feat: add github app auth",
                    "author_name": "Dev One",
                    "author_email": "dev@example.com",
                    "author_date": "2026-12-08T10:00:00Z",
                    "html_url": "https://github.com/updates-org/private-app/commit/aaaa1111",
                }
            ]
        return []

    async def mock_commit_details(owner, repo, commit_sha, access_token=None):
        assert access_token == "ghs_updates_token"
        return {
            "sha": commit_sha,
            "short_sha": commit_sha[:7],
            "parents": ["0000111100001111000011110000111100001111"],
            "message": "feat: add github app auth",
            "author_name": "Dev One",
            "commit_timestamp": "2026-12-08T10:00:00Z",
            "total_additions": 10,
            "total_deletions": 2,
            "total_files": 1,
            "files": [
                {
                    "filename": "app/auth.py",
                    "status": "modified",
                    "additions": 10,
                    "deletions": 2,
                    "patch": "@@ -1,2 +1,10 @@\n+def verify_app(): pass",
                }
            ],
        }

    monkeypatch.setattr(GitHubService, "list_recent_commits", mock_commits)
    monkeypatch.setattr(GitHubService, "get_commit_details", mock_commit_details)

    async def mock_create_inst_token(installation_id: str):
        return ("ghs_updates_token", datetime.now(timezone.utc) + timedelta(hours=1), {"repository_selection": "all"})

    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_inst_token)

    hist_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history?page=1&per_page=1",
        headers=headers,
    )
    assert hist_res.status_code == 200
    hist_data = hist_res.json()
    assert hist_data["remote_check_failed"] is False
    assert len(hist_data["commit_history"]) == 1
    assert hist_data["commit_history"][0]["short_sha"] == "aaaa111"
    assert hist_data["has_more_commits"] is True

    diff_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/commits/aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
        headers=headers,
    )
    assert diff_res.status_code == 200
    diff_data = diff_res.json()
    assert diff_data["total_files"] == 1
    assert diff_data["file_changes"][0]["path"] == "app/auth.py"
    assert "verify_app" in diff_data["file_changes"][0]["diff_patch"]

    # Rate limit surfaced meaningfully
    async def mock_rate_limited(*args, **kwargs):
        raise AppException(
            message="GitHub API rate limit exceeded.",
            status_code=429,
            code="GITHUB_RATE_LIMITED",
        )

    monkeypatch.setattr(GitHubService, "list_recent_commits", mock_rate_limited)
    rl_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history",
        headers=headers,
    )
    assert rl_res.status_code == 200
    assert rl_res.json()["remote_check_failed"] is True
    assert "rate limit" in rl_res.json()["remote_check_error"].lower()


@pytest.mark.asyncio
async def test_updates_history_survives_github_connection_sql_error_without_missing_greenlet(
    client: AsyncClient, monkeypatch
):
    from sqlalchemy.exc import OperationalError
    from app.repositories.github_connection_repository import GitHubConnectionRepository

    headers = await _register_and_login(client, "savepoint@repomind.ai", "Savepoint User")
    repo_res = await client.post(
        "/api/v1/repositories",
        headers=headers,
        json={
            "repository_url": "https://github.com/octocat/Hello-World",
            "source_type": "github_public",
            "is_private": False,
        },
    )
    assert repo_res.status_code == 201
    repo_id = repo_res.json()["id"]

    async def mock_broken_lookup(self, user_id: str):
        raise OperationalError("SELECT ... FROM github_connections", {}, Exception("no such column: auth_type"))

    async def mock_commits(owner, repo, branch=None, limit=20, access_token=None, page=1):
        return [
            {
                "sha": "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
                "short_sha": "bbbb222",
                "message": "chore: public commit",
                "author_name": "Octocat",
                "author_date": "2026-12-08T10:00:00Z",
                "html_url": "https://github.com/octocat/Hello-World/commit/bbbb2222",
            }
        ]

    monkeypatch.setattr(GitHubConnectionRepository, "get_by_user_id", mock_broken_lookup)
    monkeypatch.setattr(GitHubService, "list_recent_commits", mock_commits)

    hist_res = await client.get(
        f"/api/v1/repositories/{repo_id}/updates/history",
        headers=headers,
    )
    assert hist_res.status_code == 200
    data = hist_res.json()
    assert data["repository_id"] == repo_id
    assert len(data["commit_history"]) == 1
    assert data["commit_history"][0]["short_sha"] == "bbbb222"


@pytest.mark.asyncio
async def test_github_app_security_edge_cases_and_webhooks(client: AsyncClient, monkeypatch):
    priv_pem, _ = _generate_test_rsa_keypair()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "999002")
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "repomind-sec")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", "-----BEGIN RSA PRIVATE KEY-----")

    # Truncated PEM key rejected early by /connect and status reports app_config_error
    headers_a = await _register_and_login(client, "sec_a@repomind.ai", "Sec A")
    headers_b = await _register_and_login(client, "sec_b@repomind.ai", "Sec B")

    status_err = await client.get("/api/v1/auth/github/status", headers=headers_a)
    assert status_err.status_code == 200
    assert "truncated" in (status_err.json().get("app_config_error") or "").lower()

    conn_fail = await client.get("/api/v1/auth/github/connect", headers=headers_a)
    assert conn_fail.status_code == 400

    # Restore valid PEM
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)

    # Expired / invalid state rejected
    bad_state_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "111222", "state": "invalid.jwt.state", "setup_action": "install"},
    )
    assert bad_state_res.status_code == 400

    # Missing state on setup_action=install rejected
    no_state_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "111222", "setup_action": "install"},
    )
    assert no_state_res.status_code == 400

    async def mock_get_inst(installation_id: str) -> Dict[str, Any]:
        if installation_id == "999999":
            return {"id": 999999, "account": {"id": 1, "login": "susp", "type": "User"}, "suspended_at": "2026-12-01T00:00:00Z"}
        return {
            "id": int(installation_id),
            "account": {"id": 5151, "login": "user-a-gh", "type": "User"},
            "repository_selection": "all",
            "permissions": {"contents": "read"},
            "suspended_at": None,
        }

    async def mock_create_tok(installation_id: str):
        return ("ghs_tok_1", datetime.now(timezone.utc) + timedelta(hours=1), {"repository_selection": "all"})

    async def mock_list_repos(token: str, max_pages: int = 10):
        return []

    monkeypatch.setattr(GitHubAppService, "get_installation_details", mock_get_inst)
    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_tok)
    monkeypatch.setattr(GitHubAppService, "list_installation_repositories", mock_list_repos)

    # Suspended installation rejected
    connect_a = await client.get("/api/v1/auth/github/connect", headers=headers_a)
    state_a = connect_a.json()["authorization_url"].split("state=")[1]
    susp_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "999999", "state": state_a, "setup_action": "install"},
    )
    assert susp_res.status_code == 403

    # Connect User A validly
    ok_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "111222", "state": state_a, "setup_action": "install"},
    )
    assert ok_res.status_code == 200

    # setup_action=update without state succeeds ONLY for User A's own installation_id
    upd_a = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "111222", "setup_action": "update"},
    )
    assert upd_a.status_code == 200

    # User B cannot claim User A's installation_id even with User B's valid state
    connect_b = await client.get("/api/v1/auth/github/connect", headers=headers_b)
    state_b = connect_b.json()["authorization_url"].split("state=")[1]
    steal_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_b,
        json={"installation_id": "111222", "state": state_b, "setup_action": "install"},
    )
    assert steal_res.status_code == 403

    # Webhook fails closed when secret is empty
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "")
    closed_res = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation"},
        content=b"{}",
    )
    assert closed_res.status_code == 403

    # Webhook deduplication works when secret is configured
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "whsec_test")
    payload = json.dumps({"action": "suspend", "installation": {"id": 111222}}).encode("utf-8")
    sig = "sha256=" + hmac.new(b"whsec_test", payload, hashlib.sha256).hexdigest()
    first = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": sig, "X-GitHub-Delivery": "deliv-1"},
        content=payload,
    )
    assert first.status_code == 200
    assert first.json()["status"] == "ok"

    dup = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": sig, "X-GitHub-Delivery": "deliv-1"},
        content=payload,
    )
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"


@pytest.mark.asyncio
async def test_execute_with_token_refresh_retries_once_on_401(client: AsyncClient, monkeypatch):
    GitHubAppService.clear_token_cache()
    headers = await _register_and_login(client, "retry401@repomind.ai", "Retry User")
    me_res = await client.get("/api/v1/users/me", headers=headers)
    user_id = me_res.json()["id"]

    async with TestingSessionLocal() as session:
        session.add(
            GitHubConnection(
                user_id=user_id,
                auth_type="github_app",
                installation_id="666777",
                github_username="retry-org",
                encrypted_access_token=encrypt_secret("ghs_stale_cached"),
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
                connection_status="connected",
            )
        )
        await session.commit()

    async def mock_create_tok(installation_id: str):
        return ("ghs_fresh_after_401", datetime.now(timezone.utc) + timedelta(hours=1), {})

    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_tok)

    calls: List[str] = []

    async def op(token: Optional[str]):
        calls.append(token or "")
        if token == "ghs_stale_cached":
            raise UnauthorizedException("401 Bad credentials")
        return {"ok": True, "token": token}

    async with TestingSessionLocal() as session:
        result = await GitHubAppService.execute_with_token_refresh(
            session, user_id, op, raise_on_error=True
        )
        assert result == {"ok": True, "token": "ghs_fresh_after_401"}
        assert calls == ["ghs_stale_cached", "ghs_fresh_after_401"]
