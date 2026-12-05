import pytest
import httpx
from unittest.mock import AsyncMock, MagicMock, patch

from app.ai.exceptions import (
    InvalidResponseError,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderErrorCategory,
    ProviderServerError,
    ProviderTimeoutError,
    RateLimitedError,
)
from app.ai.nvidia_provider import NvidiaProvider
from app.ai.provider_manager import ProviderManager
from app.ai.schemas import ChatMessage, HealthStatus, RerankResult


# ---------------------------------------------------------------------------
# NVIDIA NIM Chat Tests (Mocked HTTP)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nvidia_chat_valid_completion():
    """Verifies valid OpenAI-compatible NVIDIA chat completion parsing and endpoint."""
    provider = NvidiaProvider(
        api_key="nvapi-test-key-123",
        chat_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
    )

    mock_response = MagicMock(status_code=200)
    mock_response.json.return_value = {
        "id": "chatcmpl-123",
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "parse_source() extracts AST nodes."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
    }

    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response
        res = await provider.generate_chat(
            [ChatMessage(role="user", content="Explain parse_source()")],
            system_prompt="You are a code analyzer.",
            temperature=0.1,
        )

        assert res.content == "parse_source() extracts AST nodes."
        assert res.provider == "nvidia"
        assert res.model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert res.usage.prompt_tokens == 42
        assert res.usage.completion_tokens == 18
        assert res.usage.total_tokens == 60

        call_args, call_kwargs = mock_post.call_args
        assert call_args[0] == "/chat/completions"
        payload = call_kwargs["json"]
        assert payload["model"] == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert payload["stream"] is False
        assert payload["messages"][0]["role"] == "system"
        assert payload["messages"][1]["role"] == "user"

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_invalid_api_key_401_and_403_no_retry():
    """Verifies HTTP 401/403 raises ProviderAuthenticationError immediately without retries."""
    provider = NvidiaProvider(api_key="nvapi-bad-key", max_retries=3, retry_backoff_seconds=0.0)

    for status_code in (401, 403):
        mock_response = MagicMock(status_code=status_code, text="Unauthorized API key")
        with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            with pytest.raises(ProviderAuthenticationError) as exc_info:
                await provider.generate_chat([ChatMessage(role="user", content="hello")])

            assert exc_info.value.status_code == status_code
            assert exc_info.value.is_recoverable is False
            assert mock_post.call_count == 1  # Never retried

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_missing_api_key():
    """Verifies empty NVIDIA_API_KEY fails immediately before making network calls."""
    provider = NvidiaProvider(api_key="")
    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        with pytest.raises(ProviderAuthenticationError):
            await provider.generate_chat([ChatMessage(role="user", content="hello")])
        mock_post.assert_not_called()
    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_unsupported_model_404_no_retry():
    """Verifies HTTP 404 raises ModelNotFoundError immediately without retries."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=2, retry_backoff_seconds=0.0)
    mock_response = MagicMock(status_code=404, text="Model not found")

    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response
        with pytest.raises(ModelNotFoundError) as exc_info:
            await provider.generate_chat([ChatMessage(role="user", content="hi")], model="nvidia/nonexistent")

        assert exc_info.value.category == ProviderErrorCategory.MODEL_NOT_FOUND
        assert mock_post.call_count == 1

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_rate_limit_retries_and_raises():
    """Verifies HTTP 429 retries up to max_retries then raises RateLimitedError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=2, retry_backoff_seconds=0.0)
    mock_response = MagicMock(status_code=429, text="Rate limit exceeded", headers={})

    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response
        with pytest.raises(RateLimitedError):
            await provider.generate_chat([ChatMessage(role="user", content="hello")])

        assert mock_post.call_count == 3  # 1 initial + 2 retries

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_rate_limit_recovers_on_retry():
    """Verifies transient 429 recovers when a subsequent retry returns 200."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=2, retry_backoff_seconds=0.0)
    resp_429 = MagicMock(status_code=429, text="Too many requests", headers={})
    resp_200 = MagicMock(status_code=200)
    resp_200.json.return_value = {
        "choices": [{"message": {"role": "assistant", "content": "Recovered!"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }

    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        mock_post.side_effect = [resp_429, resp_200]
        res = await provider.generate_chat([ChatMessage(role="user", content="hello")])
        assert res.content == "Recovered!"
        assert mock_post.call_count == 2

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_timeout():
    """Verifies ReadTimeout retries boundedly then raises ProviderTimeoutError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=1, retry_backoff_seconds=0.0)

    with patch.object(provider._client, "post", side_effect=httpx.ReadTimeout("Read timed out")) as mock_post:
        with pytest.raises(ProviderTimeoutError) as exc_info:
            await provider.generate_chat([ChatMessage(role="user", content="hello")])
        assert exc_info.value.category == ProviderErrorCategory.TIMEOUT_ERROR
        assert mock_post.call_count == 2

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_empty_response():
    """Verifies empty choices or blank content raises InvalidResponseError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=0)

    empty_choices = MagicMock(status_code=200)
    empty_choices.json.return_value = {"choices": []}
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=empty_choices):
        with pytest.raises(InvalidResponseError):
            await provider.generate_chat([ChatMessage(role="user", content="hello")])

    blank_content = MagicMock(status_code=200)
    blank_content.json.return_value = {"choices": [{"message": {"role": "assistant", "content": "   "}}]}
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=blank_content):
        with pytest.raises(InvalidResponseError):
            await provider.generate_chat([ChatMessage(role="user", content="hello")])

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_chat_server_error_5xx():
    """Verifies HTTP 500/503 raises ProviderServerError after bounded retries."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=1, retry_backoff_seconds=0.0)
    mock_resp = MagicMock(status_code=503, text="Service unavailable")

    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=mock_resp) as mock_post:
        with pytest.raises(ProviderServerError) as exc_info:
            await provider.generate_chat([ChatMessage(role="user", content="hello")])
        assert exc_info.value.status_code == 503
        assert mock_post.call_count == 2

    await provider.close()


# ---------------------------------------------------------------------------
# NVIDIA NIM Embedding Tests (Mocked HTTP)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nvidia_embedding_valid_single_and_2048_dim():
    """Verifies single query embedding uses input_type='query' and validates 2048-dim vectors."""
    provider = NvidiaProvider(
        api_key="nvapi-test",
        embedding_model="nvidia/nemotron-3.5-embed-1b",
    )

    mock_vec = [0.1, -0.2, 0.3] + [0.0] * 2045
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "model": "nvidia/nemotron-3.5-embed-1b",
        "data": [{"index": 0, "embedding": mock_vec}],
    }

    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=mock_resp) as mock_post:
        emb = await provider.generate_embedding("How does auth work?", input_type="query")
        assert emb.provider == "nvidia"
        assert emb.model == "nvidia/nemotron-3.5-embed-1b"
        assert emb.dimension == 2048
        assert len(emb.embedding) == 2048

        call_args, call_kwargs = mock_post.call_args
        assert call_args[0] == "/embeddings"
        assert call_kwargs["json"]["input_type"] == "query"
        assert call_kwargs["json"]["encoding_format"] == "float"

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_embedding_batch_passage():
    """Verifies batch embedding preserves index order and uses input_type='passage'."""
    provider = NvidiaProvider(api_key="nvapi-test")

    vec0 = [0.5] * 2048
    vec1 = [0.9] * 2048
    mock_resp = MagicMock(status_code=200)
    # Intentionally out-of-order response indices to verify sorting
    mock_resp.json.return_value = {
        "data": [
            {"index": 1, "embedding": vec1},
            {"index": 0, "embedding": vec0},
        ]
    }

    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=mock_resp) as mock_post:
        res = await provider.generate_embeddings_batch(["chunk zero", "chunk one"], input_type="passage")
        assert len(res) == 2
        assert res[0].embedding[0] == 0.5
        assert res[1].embedding[0] == 0.9
        assert res[0].dimension == 2048
        assert mock_post.call_args[1]["json"]["input_type"] == "passage"

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_embedding_empty_input_rejected():
    """Verifies empty single/batch inputs reject cleanly or return empty list."""
    provider = NvidiaProvider(api_key="nvapi-test")

    with pytest.raises(InvalidResponseError):
        await provider.generate_embedding("   ")

    assert await provider.generate_embeddings_batch([]) == []

    with pytest.raises(InvalidResponseError):
        await provider.generate_embeddings_batch(["valid", "   "])

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_embedding_invalid_response_and_non_finite():
    """Verifies non-finite vectors, missing data, and inconsistent dimensions raise InvalidResponseError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=0)

    nan_resp = MagicMock(status_code=200)
    nan_resp.json.return_value = {"data": [{"index": 0, "embedding": [0.1, float("nan")]}]}
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=nan_resp):
        with pytest.raises(InvalidResponseError):
            await provider.generate_embedding("def foo(): pass")

    mismatch_resp = MagicMock(status_code=200)
    mismatch_resp.json.return_value = {
        "data": [
            {"index": 0, "embedding": [0.1] * 2048},
            {"index": 1, "embedding": [0.2] * 768},
        ]
    }
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=mismatch_resp):
        with pytest.raises(InvalidResponseError):
            await provider.generate_embeddings_batch(["a", "b"])

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_embedding_timeout():
    """Verifies embedding timeouts raise ProviderTimeoutError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=0)
    with patch.object(provider._client, "post", side_effect=httpx.ConnectTimeout("Timed out")):
        with pytest.raises(ProviderTimeoutError):
            await provider.generate_embedding("def foo(): pass")
    await provider.close()


# ---------------------------------------------------------------------------
# NVIDIA NIM Reranking Tests (Mocked HTTP)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nvidia_rerank_valid_and_score_sorting():
    """Verifies reranking parses logits, sorts descending, and slices to top_n."""
    provider = NvidiaProvider(
        api_key="nvapi-test",
        rerank_model="nvidia/nemotron-3.5-rerank-1b",
    )

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "rankings": [
            {"index": 0, "logit": -2.5},
            {"index": 2, "logit": 1.85},
            {"index": 1, "logit": 0.42},
        ],
        "usage": {"prompt_tokens": 110, "total_tokens": 110},
    }

    passages = ["passage 0", "passage 1", "passage 2"]
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=mock_resp) as mock_post:
        res: RerankResult = await provider.rerank("authentication handler", passages, top_n=2)
        assert res.provider == "nvidia"
        assert res.model == "nvidia/nemotron-3.5-rerank-1b"
        assert len(res.items) == 2
        assert res.items[0].index == 2
        assert res.items[0].logit == 1.85
        assert res.items[1].index == 1
        assert res.items[1].logit == 0.42
        assert res.prompt_tokens == 110

        url_arg = mock_post.call_args[0][0]
        assert "ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-rerank-1b/reranking" in url_arg
        payload = mock_post.call_args[1]["json"]
        assert payload["query"] == {"text": "authentication handler"}
        assert len(payload["passages"]) == 3

    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_rerank_empty_candidates_skips_api():
    """Verifies empty candidate passages do not invoke external rerank HTTP calls."""
    provider = NvidiaProvider(api_key="nvapi-test")
    with patch.object(provider._client, "post", new_callable=AsyncMock) as mock_post:
        res = await provider.rerank("query", [])
        assert res.items == []
        mock_post.assert_not_called()
    await provider.close()


@pytest.mark.asyncio
async def test_nvidia_rerank_invalid_response_and_failure():
    """Verifies invalid ranking indices/scores raise InvalidResponseError and HTTP failures raise AIProviderError."""
    provider = NvidiaProvider(api_key="nvapi-test", max_retries=0)

    bad_idx_resp = MagicMock(status_code=200)
    bad_idx_resp.json.return_value = {"rankings": [{"index": 99, "logit": 1.0}]}
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=bad_idx_resp):
        with pytest.raises(InvalidResponseError):
            await provider.rerank("query", ["p0"])

    fail_resp = MagicMock(status_code=500, text="Reranker failure")
    with patch.object(provider._client, "post", new_callable=AsyncMock, return_value=fail_resp):
        with pytest.raises(ProviderServerError):
            await provider.rerank("query", ["p0", "p1"])

    await provider.close()


# ---------------------------------------------------------------------------
# Health Check & Secret Redaction Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nvidia_health_checks():
    """Verifies health checks handle unconfigured, connected, and auth-failed states without inference calls."""
    unconfigured = NvidiaProvider(api_key="")
    h0 = await unconfigured.check_health()
    assert h0.is_available is False
    assert h0.status == HealthStatus.NOT_CONFIGURED
    await unconfigured.close()

    configured = NvidiaProvider(api_key="nvapi-test")
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {
        "data": [
            {"id": "nvidia/nemotron-3.5-super-vl-120b-a12b"},
            {"id": "nvidia/nemotron-3.5-embed-1b"},
        ]
    }
    with patch.object(configured._client, "get", new_callable=AsyncMock, return_value=ok_resp):
        h1 = await configured.check_health()
        assert h1.is_available is True
        assert h1.status == HealthStatus.CONNECTED
        assert h1.has_generation_model is True
        assert h1.has_embedding_model is True
        assert h1.has_rerank_model is True

    auth_resp = MagicMock(status_code=401, text="Bad key")
    with patch.object(configured._client, "get", new_callable=AsyncMock, return_value=auth_resp):
        h2 = await configured.check_health()
        assert h2.is_available is False
        assert h2.status == HealthStatus.AUTHENTICATION_FAILED

    await configured.close()


def test_secret_redaction_before_nvidia_dispatch():
    """Verifies API keys, DB passwords, and tokens are redacted before leaving the backend."""
    manager = ProviderManager()
    prompt = (
        "Config: api_key='nvapi-1234567890abcdef' "
        "token: ghp_111122223333444455556666777788889999 "
        "db: postgresql://postgres:SuperSecret99@db.example.supabase.co:5432/postgres"
    )
    sanitized = manager.sanitize_text(prompt)

    assert "nvapi-1234567890abcdef" not in sanitized
    assert "ghp_111122223333444455556666777788889999" not in sanitized
    assert "SuperSecret99" not in sanitized
    assert "[REDACTED_SECRET]" in sanitized
