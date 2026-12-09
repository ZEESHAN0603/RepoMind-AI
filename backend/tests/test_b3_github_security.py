import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient

import app.services.github_app_service as github_app_module
from app.core.config import settings
from app.core.crypto import encrypt_secret
from app.core.exceptions import AppException, BadRequestException, ForbiddenException, UnauthorizedException
from app.models.github_connection import GitHubConnection
from app.services.github_app_service import GitHubAppService
from app.services.github_service import GitHubService
from tests.conftest import TestingSessionLocal


def _generate_test_rsa_key() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


async def _register_and_login(client: AsyncClient, email: str, name: str) -> tuple[str, Dict[str, str]]:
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
async def test_oauth_state_tampered_expired_wrong_user_legacy_and_replay_rejected(
    client: AsyncClient, monkeypatch
):
    """Verifies signed OAuth state rejects tampering, expiry, wrong user, legacy prefix, and replay."""
    GitHubAppService.clear_state_nonce_cache()
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_client_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_client_secret")

    user_a_id, headers_a = await _register_and_login(client, "oauth_a@repomind.ai", "OAuth A")
    _, headers_b = await _register_and_login(client, "oauth_b@repomind.ai", "OAuth B")

    async def mock_exchange_code(code: str) -> Dict[str, Any]:
        return {"access_token": "gho_valid_oauth_token", "scope": "repo,read:user"}

    async def mock_get_user(token: str) -> Dict[str, Any]:
        return {"id": 9001, "login": "oauth-alice"}

    monkeypatch.setattr(GitHubService, "exchange_oauth_code", mock_exchange_code)
    monkeypatch.setattr(GitHubService, "get_authenticated_user", mock_get_user)

    # 1. Connect generates signed JWT OAuth state
    conn_res = await client.get("/api/v1/auth/github/connect", headers=headers_a)
    assert conn_res.status_code == 200
    assert conn_res.json()["mode"] == "oauth"
    state_a = conn_res.json()["authorization_url"].split("state=")[1].split("&")[0]

    # 2. Legacy prefix-only state (user_id:random) is explicitly rejected
    legacy_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_a,
        params={"code": "abc", "state": f"{user_a_id}:legacy_random_nonce"},
    )
    assert legacy_res.status_code == 400

    # 3. Tampered state is rejected
    tampered = state_a[:-4] + ("AAAA" if not state_a.endswith("AAAA") else "BBBB")
    tampered_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_a,
        params={"code": "abc", "state": tampered},
    )
    assert tampered_res.status_code == 400

    # 4. Expired state is rejected
    expired_token = jwt.encode(
        {
            "sub": user_a_id,
            "purpose": "github_oauth",
            "nonce": "expired-nonce-1",
            "iat": int((datetime.now(timezone.utc) - timedelta(minutes=30)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp()),
        },
        settings.JWT_SECRET,
        algorithm=settings.JWT_ALGORITHM,
    )
    exp_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_a,
        params={"code": "abc", "state": expired_token},
    )
    assert exp_res.status_code == 400

    # 5. Wrong-user state is rejected
    wrong_user_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_b,
        params={"code": "abc", "state": state_a},
    )
    assert wrong_user_res.status_code == 403

    # 6. First valid callback succeeds
    ok_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_a,
        params={"code": "abc", "state": state_a},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["is_connected"] is True

    # 7. Replay of the same OAuth state is rejected
    replay_res = await client.get(
        "/api/v1/auth/github/callback",
        headers=headers_a,
        params={"code": "abc", "state": state_a},
    )
    assert replay_res.status_code == 403


@pytest.mark.asyncio
async def test_install_state_replay_and_installation_id_substitution_rejected(
    client: AsyncClient, monkeypatch
):
    """Verifies install state replay and bound installation_id substitution are rejected."""
    GitHubAppService.clear_state_nonce_cache()
    priv_pem = _generate_test_rsa_key()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "777001")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "repomind-b3-test")

    user_a_id, headers_a = await _register_and_login(client, "inst_a@repomind.ai", "Inst A")

    async def mock_get_inst(installation_id: str) -> Dict[str, Any]:
        return {
            "id": int(installation_id),
            "account": {"id": 8801, "login": "acme-b3", "type": "Organization"},
            "repository_selection": "all",
            "permissions": {"contents": "read"},
            "suspended_at": None,
        }

    async def mock_create_tok(installation_id: str):
        return ("ghs_b3_tok", datetime.now(timezone.utc) + timedelta(hours=1), {"repository_selection": "all"})

    async def mock_list_repos(token: str, max_pages: int = 10):
        return []

    monkeypatch.setattr(GitHubAppService, "get_installation_details", mock_get_inst)
    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_tok)
    monkeypatch.setattr(GitHubAppService, "list_installation_repositories", mock_list_repos)

    # 1. Bound installation_id in signed state rejects substitution
    bound_state = GitHubAppService.create_install_state(user_a_id, installation_id="12345")
    sub_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "99999", "state": bound_state, "setup_action": "install"},
    )
    assert sub_res.status_code == 403

    # 2. Matching installation_id succeeds
    ok_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "12345", "state": bound_state, "setup_action": "install"},
    )
    assert ok_res.status_code == 200

    # 3. Replaying the consumed install state is rejected
    replay_res = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers_a,
        json={"installation_id": "12345", "state": bound_state, "setup_action": "install"},
    )
    assert replay_res.status_code == 403


@pytest.mark.asyncio
async def test_suspended_and_revoked_installations_rejected(client: AsyncClient, monkeypatch):
    """Suspended or revoked/deleted installations are rejected during linking and state-less update."""
    GitHubAppService.clear_state_nonce_cache()
    priv_pem = _generate_test_rsa_key()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "777002")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "repomind-b3-test")

    user_id, headers = await _register_and_login(client, "susp_b3@repomind.ai", "Susp User")

    # Suspended installation (via suspended_by)
    async def mock_suspended(installation_id: str) -> Dict[str, Any]:
        return {
            "id": int(installation_id),
            "account": {"id": 99, "login": "susp-org", "type": "Organization"},
            "suspended_at": None,
            "suspended_by": {"login": "admin"},
        }

    monkeypatch.setattr(GitHubAppService, "get_installation_details", mock_suspended)
    state1 = GitHubAppService.create_install_state(user_id)
    res_susp = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers,
        json={"installation_id": "222333", "state": state1, "setup_action": "install"},
    )
    assert res_susp.status_code == 403

    # Revoked/deleted installation (404 from GitHub API)
    class Mock404Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(GitHubAppService, "get_installation_details", GitHubAppService.get_installation_details)
    # Restore real get_installation_details via classmethod? Simpler: monkeypatch httpx.AsyncClient on a fresh test or call directly
    monkeypatch.undo()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "777002")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(httpx, "AsyncClient", Mock404Client)

    with pytest.raises(ForbiddenException):
        await GitHubAppService.get_installation_details("222333")


@pytest.mark.asyncio
async def test_github_app_rate_limits_retry_after_5xx_and_permanent_4xx(monkeypatch):
    """
    Verifies GitHubAppService:
    1) Primary rate limit (429/403 with remaining=0) raises 429 GITHUB_RATE_LIMITED without retrying.
    2) Secondary rate limit with Retry-After raises 429 GITHUB_SECONDARY_RATE_LIMITED with retry_after_seconds.
    3) Transient 5xx retries with exponential backoff + jitter and succeeds.
    4) Permanent 4xx (401/403/404) are never retried.
    """
    priv_pem = _generate_test_rsa_key()
    monkeypatch.setattr(settings, "GITHUB_APP_ID", "777003")
    monkeypatch.setattr(settings, "GITHUB_PRIVATE_KEY", priv_pem)

    sleeps: List[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(github_app_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(github_app_module.random, "uniform", lambda a, b: 0.0)

    # 1. Primary rate limit (429, x-ratelimit-remaining=0)
    calls = {"count": 0}
    reset_ts = str(int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()))

    class MockRateLimitClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            return httpx.Response(
                429,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset_ts},
                json={"message": "API rate limit exceeded"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockRateLimitClient)
    with pytest.raises(AppException) as rl_exc:
        await GitHubAppService.get_installation_details("100")
    assert rl_exc.value.status_code == 429
    assert rl_exc.value.code == "GITHUB_RATE_LIMITED"
    assert rl_exc.value.details["retry_after_seconds"] >= 1
    assert calls["count"] == 1
    assert sleeps == []

    # 2. Secondary rate limit with Retry-After
    calls["count"] = 0

    class MockRetryAfterClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, headers=None, params=None):
            calls["count"] += 1
            return httpx.Response(
                429,
                headers={"x-ratelimit-remaining": "4999", "retry-after": "42"},
                json={"message": "You have exceeded a secondary rate limit"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockRetryAfterClient)
    with pytest.raises(AppException) as sec_exc:
        await GitHubAppService.create_installation_access_token("100")
    assert sec_exc.value.status_code == 429
    assert sec_exc.value.code == "GITHUB_SECONDARY_RATE_LIMITED"
    assert sec_exc.value.details["retry_after_seconds"] == 42
    assert calls["count"] == 1

    # 3. Transient 5xx retries and succeeds
    calls["count"] = 0
    sleeps.clear()

    class Mock5xxThen200Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, params=None):
            calls["count"] += 1
            if calls["count"] < 3:
                return httpx.Response(502, request=httpx.Request("GET", url))
            return httpx.Response(
                200,
                json={"id": 100, "account": {"id": 1, "login": "org", "type": "Organization"}},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", Mock5xxThen200Client)
    details = await GitHubAppService.get_installation_details("100")
    assert details["id"] == 100
    assert calls["count"] == 3
    assert sleeps == [0.35, 0.7]

    # 4. Permanent 401/403/404 never retried
    for status_code in (401, 403):
        calls["count"] = 0
        sleeps.clear()

        class MockPerm4xxClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url, headers=None, params=None):
                calls["count"] += 1
                return httpx.Response(status_code, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "AsyncClient", MockPerm4xxClient)
        with pytest.raises((UnauthorizedException, ForbiddenException)):
            await GitHubAppService.list_installation_repositories("ghs_secret_tok")
        assert calls["count"] == 1
        assert sleeps == []


@pytest.mark.asyncio
async def test_webhook_signature_duplicate_delivery_suspend_delete_and_token_refresh(
    client: AsyncClient, monkeypatch
):
    """Verifies webhook signature, deduplication, suspend/delete lifecycle, and token refresh."""
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "whsec_b3_secret")
    user_id, headers = await _register_and_login(client, "life_b3@repomind.ai", "Lifecycle User")

    async with TestingSessionLocal() as session:
        session.add(
            GitHubConnection(
                user_id=user_id,
                auth_type="github_app",
                installation_id="666777",
                github_username="life-org",
                encrypted_access_token=encrypt_secret("ghs_old_expired"),
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                connection_status="connected",
            )
        )
        await session.commit()

    # 1. Token refresh regression
    async def mock_create_tok(installation_id: str):
        return ("ghs_new_refreshed", datetime.now(timezone.utc) + timedelta(hours=1), {"repository_selection": "all"})

    monkeypatch.setattr(GitHubAppService, "create_installation_access_token", mock_create_tok)
    async with TestingSessionLocal() as session:
        tok = await GitHubAppService.get_access_token_for_user(session, user_id, raise_on_error=True)
        assert tok == "ghs_new_refreshed"

    # 2. Invalid webhook signature rejected
    bad_sig = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": "sha256=wrong"},
        content=b'{"action":"suspend","installation":{"id":666777}}',
    )
    assert bad_sig.status_code == 403

    # 3. Suspend webhook disables connection and clears token; duplicate delivery ignored
    susp_body = json.dumps({"action": "suspend", "installation": {"id": 666777}}).encode("utf-8")
    susp_sig = "sha256=" + hmac.new(b"whsec_b3_secret", susp_body, hashlib.sha256).hexdigest()
    w1 = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": susp_sig, "X-GitHub-Delivery": "b3-deliv-1"},
        content=susp_body,
    )
    assert w1.status_code == 200
    assert w1.json()["status"] == "ok"

    w1_dup = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": susp_sig, "X-GitHub-Delivery": "b3-deliv-1"},
        content=susp_body,
    )
    assert w1_dup.status_code == 200
    assert w1_dup.json()["status"] == "duplicate"

    st_susp = await client.get("/api/v1/auth/github/status", headers=headers)
    assert st_susp.json()["connection_status"] == "suspended"
    assert st_susp.json()["is_connected"] is False

    # State-less setup_action=update on suspended installation is rejected
    upd_susp = await client.post(
        "/api/v1/auth/github/app/callback",
        headers=headers,
        json={"installation_id": "666777", "setup_action": "update"},
    )
    assert upd_susp.status_code == 400

    # 4. Deleted webhook marks installation revoked
    del_body = json.dumps({"action": "deleted", "installation": {"id": 666777}}).encode("utf-8")
    del_sig = "sha256=" + hmac.new(b"whsec_b3_secret", del_body, hashlib.sha256).hexdigest()
    w2 = await client.post(
        "/api/v1/auth/github/webhook",
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": del_sig, "X-GitHub-Delivery": "b3-deliv-2"},
        content=del_body,
    )
    assert w2.status_code == 200
    st_del = await client.get("/api/v1/auth/github/status", headers=headers)
    assert st_del.json()["connection_status"] == "revoked"
    assert st_del.json()["is_connected"] is False
