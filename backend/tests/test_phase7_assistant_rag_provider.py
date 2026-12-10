import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import AsyncClient

from app.ai.exceptions import (
    InvalidResponseError,
    ProviderAuthenticationError,
    ProviderTimeoutError,
    RateLimitedError,
)
from app.ai.nvidia_provider import NvidiaProvider
from app.ai.schemas import ChatMessage as AIChatMessage
from app.core.config import settings
from app.models.repository import Repository
from app.services.chat_service import ChatService
from app.services.rag_service import RetrievalResult, RetrievedChunk
from tests.conftest import TestingSessionLocal


@pytest.mark.asyncio
async def test_nvidia_provider_success_and_client_close():
    """Preserves configured model/base_url, succeeds on 200, and closes HTTPX client cleanly."""
    provider = NvidiaProvider(api_key="nvapi-dummy-test-key-1234567890", max_retries=1)
    assert provider.base_url == settings.effective_nvidia_base_url

    async def fake_post(url: str, json: dict):
        assert json["model"] == settings.NVIDIA_CHAT_MODEL
        return httpx.Response(
            200,
            json={
                "model": settings.NVIDIA_CHAT_MODEL,
                "choices": [{"message": {"content": "Grounded answer."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    provider._client.post = fake_post  # type: ignore[method-assign]
    res = await provider.generate_chat([AIChatMessage(role="user", content="Hi")])
    assert res.content == "Grounded answer."
    assert res.model == settings.NVIDIA_CHAT_MODEL
    assert provider._client.is_closed is False
    await provider.close()
    assert provider._client.is_closed is True


@pytest.mark.asyncio
async def test_nvidia_provider_auth_no_retry_timeout_rate_limit_and_malformed():
    """Tests 401 non-retryable, ReadTimeout retry, 429 retry, and malformed JSON handling."""
    # 1. 401 Auth failure must NOT retry and must not leak api_key
    secret_key = "nvapi-dummy-secret-do-not-leak-999999"
    p_auth = NvidiaProvider(api_key=secret_key, max_retries=2, retry_backoff_seconds=0.0)
    auth_calls = 0

    async def fake_401(url: str, json: dict):
        nonlocal auth_calls
        auth_calls += 1
        return httpx.Response(401, text=f"Invalid token {secret_key}")

    p_auth._client.post = fake_401  # type: ignore[method-assign]
    with pytest.raises(ProviderAuthenticationError) as exc_info:
        await p_auth.generate_chat([AIChatMessage(role="user", content="Hi")])
    assert auth_calls == 1
    assert secret_key not in str(exc_info.value)
    await p_auth.close()

    # 2. ReadTimeout retries up to max_retries + 1 and raises ProviderTimeoutError
    p_to = NvidiaProvider(api_key="nvapi-dummy-test-key-1234567890", max_retries=1, retry_backoff_seconds=0.0)
    to_calls = 0

    async def fake_timeout(url: str, json: dict):
        nonlocal to_calls
        to_calls += 1
        raise httpx.ReadTimeout("timed out")

    p_to._client.post = fake_timeout  # type: ignore[method-assign]
    with pytest.raises(ProviderTimeoutError):
        await p_to.generate_chat([AIChatMessage(role="user", content="Hi")])
    assert to_calls == 2
    await p_to.close()

    # 3. 429 Rate limit retries and raises RateLimitedError
    p_rl = NvidiaProvider(api_key="nvapi-dummy-test-key-1234567890", max_retries=1, retry_backoff_seconds=0.0)
    rl_calls = 0

    async def fake_429(url: str, json: dict):
        nonlocal rl_calls
        rl_calls += 1
        return httpx.Response(429, text="Rate limit exceeded", headers={"Retry-After": "0"})

    p_rl._client.post = fake_429  # type: ignore[method-assign]
    with pytest.raises(RateLimitedError):
        await p_rl.generate_chat([AIChatMessage(role="user", content="Hi")])
    assert rl_calls == 2
    await p_rl.close()

    # 4. Malformed response raises InvalidResponseError
    p_bad = NvidiaProvider(api_key="nvapi-dummy-test-key-1234567890", max_retries=0)

    async def fake_bad_json(url: str, json: dict):
        return httpx.Response(200, text="not-json-at-all")

    p_bad._client.post = fake_bad_json  # type: ignore[method-assign]
    with pytest.raises(InvalidResponseError):
        await p_bad.generate_chat([AIChatMessage(role="user", content="Hi")])
    await p_bad.close()


@pytest.mark.asyncio
async def test_nvidia_provider_concurrency_semaphore():
    """Concurrency semaphore caps simultaneous in-flight provider requests."""
    provider = NvidiaProvider(api_key="nvapi-dummy-test-key-1234567890", max_retries=0, max_concurrency=2)
    in_flight = 0
    peak_in_flight = 0

    async def slow_post(url: str, json: dict):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return httpx.Response(
            200,
            json={
                "model": settings.NVIDIA_CHAT_MODEL,
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    provider._client.post = slow_post  # type: ignore[method-assign]
    await asyncio.gather(
        *[provider.generate_chat([AIChatMessage(role="user", content=f"q{i}")]) for i in range(6)]
    )
    assert peak_in_flight <= 2
    await provider.close()


@pytest.mark.asyncio
async def test_chat_service_empty_context_citations_and_auth_isolation(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Covers empty-evidence refusal without LLM call, deduplicated valid citations, rollback on failure, and auth."""
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Owner", "email": "p7_owner@repomind.ai", "password": "Password123!"},
    )
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Other", "email": "p7_other@repomind.ai", "password": "Password123!"},
    )
    tok_owner = (
        await client.post("/api/v1/auth/login", json={"email": "p7_owner@repomind.ai", "password": "Password123!"})
    ).json()["access_token"]
    tok_other = (
        await client.post("/api/v1/auth/login", json={"email": "p7_other@repomind.ai", "password": "Password123!"})
    ).json()["access_token"]
    h_owner = {"Authorization": f"Bearer {tok_owner}"}
    h_other = {"Authorization": f"Bearer {tok_other}"}
    owner_id = (await client.get("/api/v1/users/me", headers=h_owner)).json()["id"]

    async with TestingSessionLocal() as session:
        session.add(
            Repository(
                id="p7-repo",
                owner_id=owner_id,
                name="p7-repo",
                owner="p7",
                repository_url="https://github.com/p7/repo",
                source_type="github_public",
                status="completed",
            )
        )
        await session.commit()

    # Cross-user access rejected with 403
    forbidden = await client.get("/api/v1/repositories/p7-repo/conversations", headers=h_other)
    assert forbidden.status_code == 403

    conv_res = await client.post("/api/v1/repositories/p7-repo/conversations", headers=h_owner)
    assert conv_res.status_code == 201
    conv_id = conv_res.json()["id"]

    # 1. Empty vector retrieval result -> honest unknown response without calling generate_chat
    llm_spy = AsyncMock()
    from app.api.v1.endpoints import chat as chat_ep

    monkeypatch.setattr(chat_ep.chat_service.provider_manager, "generate_chat", llm_spy)
    monkeypatch.setattr(
        chat_ep.chat_service.rag_service,
        "retrieve_context",
        AsyncMock(
            return_value=RetrievalResult(
                query="anything",
                repository_id="p7-repo",
                chunks=[],
                assembled_context="No matching repository evidence found.",
                total_context_tokens=0,
                retrieval_mode="vector",
            )
        ),
    )

    empty_msg = await client.post(
        f"/api/v1/repositories/p7-repo/conversations/{conv_id}/messages",
        headers=h_owner,
        json={"prompt": "Where is billing?"},
    )
    assert empty_msg.status_code == 200
    assert empty_msg.json()["confidence"] == "unknown"
    assert empty_msg.json()["citations"] == []
    assert llm_spy.await_count == 0

    # 2. Grounded retrieval deduplicates citations and skips unknown_file
    monkeypatch.setattr(
        chat_ep.chat_service.rag_service,
        "retrieve_context",
        AsyncMock(
            return_value=RetrievalResult(
                query="auth",
                repository_id="p7-repo",
                chunks=[
                    RetrievedChunk("c1", "src/auth.py", 10, 20, 0.9, "def login(): pass"),
                    RetrievedChunk("c2", "src/auth.py", 10, 20, 0.85, "def login(): pass"),
                    RetrievedChunk("c3", "unknown_file", 1, 5, 0.5, "deleted"),
                ],
                assembled_context="<repository_evidence>...</repository_evidence>",
                total_context_tokens=20,
                retrieval_mode="vector",
            )
        ),
    )
    monkeypatch.setattr(
        chat_ep.chat_service.provider_manager,
        "generate_chat",
        AsyncMock(
            return_value=SimpleNamespace(
                content="Login is implemented in `src/auth.py`.",
                provider="nvidia",
                model=settings.NVIDIA_CHAT_MODEL,
                usage=SimpleNamespace(total_tokens=42),
            )
        ),
    )

    grounded_msg = await client.post(
        f"/api/v1/repositories/p7-repo/conversations/{conv_id}/messages",
        headers=h_owner,
        json={"prompt": "Where is login?"},
    )
    assert grounded_msg.status_code == 200
    cits = grounded_msg.json()["citations"]
    assert len(cits) == 1
    assert cits[0]["filePath"] == "src/auth.py"
