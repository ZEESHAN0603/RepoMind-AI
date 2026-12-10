import asyncio
import math
import time
import weakref
from typing import Any, Dict, List, Optional
import httpx

from app.ai.base import BaseLLMProvider
from app.ai.exceptions import (
    ContentSafetyRejectedError,
    ContextLengthExceededError,
    InvalidResponseError,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderServerError,
    ProviderTimeoutError,
    RateLimitedError,
)
from app.ai.schemas import (
    ChatMessage,
    EmbeddingResult,
    GenerationResult,
    HealthStatus,
    ProviderHealth,
    RerankResult,
    RerankResultItem,
    TokenUsage,
)
from app.core.config import settings
from app.core.logging import logger


class NvidiaProvider(BaseLLMProvider):
    """
    Unified NVIDIA NIM API provider for chat completions, dense embeddings,
    and passage reranking with bounded retries and strict response validation.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        chat_model: Optional[str] = None,
        embedding_model: Optional[str] = None,
        rerank_model: Optional[str] = None,
        rerank_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        connect_timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        retry_backoff_seconds: Optional[float] = None,
        max_concurrency: int = 8,
    ) -> None:
        self._api_key = (api_key if api_key is not None else settings.NVIDIA_API_KEY).strip()
        self._base_url = (base_url or settings.effective_nvidia_base_url).rstrip("/")
        self._chat_model = (chat_model or settings.NVIDIA_CHAT_MODEL).strip()
        self._embedding_model = (embedding_model or settings.NVIDIA_EMBEDDING_MODEL).strip()
        self._rerank_model = (rerank_model or settings.NVIDIA_RERANK_MODEL).strip()
        self._explicit_rerank_url = (
            rerank_url.strip()
            if rerank_url is not None
            else settings.NVIDIA_RERANK_URL.strip()
        )
        self._timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.NVIDIA_TIMEOUT_SECONDS
        )
        self._connect_timeout_seconds = (
            connect_timeout_seconds
            if connect_timeout_seconds is not None
            else settings.NVIDIA_CONNECT_TIMEOUT_SECONDS
        )
        self._max_retries = max(0, max_retries if max_retries is not None else settings.NVIDIA_MAX_RETRIES)
        self._retry_backoff_seconds = (
            retry_backoff_seconds
            if retry_backoff_seconds is not None
            else settings.NVIDIA_RETRY_BACKOFF_SECONDS
        )
        self._max_concurrency = max(1, max_concurrency)
        self._loop_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
            weakref.WeakKeyDictionary()
        )

        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(
                timeout=self._timeout_seconds,
                connect=self._connect_timeout_seconds,
            ),
            verify=True,
        )

    @property
    def provider_name(self) -> str:
        return "nvidia"

    @property
    def base_url(self) -> str:
        return self._base_url

    def _resolve_rerank_url(self, target_model: str) -> str:
        if self._explicit_rerank_url:
            return self._explicit_rerank_url
        return f"https://ai.api.nvidia.com/v1/retrieval/{target_model}/reranking"

    def _get_semaphore(self) -> asyncio.Semaphore:
        """Returns an event-loop-scoped semaphore to bound concurrent NVIDIA NIM calls."""
        loop = asyncio.get_running_loop()
        sem = self._loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self._max_concurrency)
            self._loop_semaphores[loop] = sem
        return sem

    async def close(self) -> None:
        if not self._client.is_closed:
            await self._client.aclose()

    def _require_api_key(self) -> None:
        if not self._api_key:
            raise ProviderAuthenticationError(
                "NVIDIA_API_KEY is not configured in the backend environment.",
                provider=self.provider_name,
                status_code=401,
            )

    def _sanitize_error_text(self, text: str) -> str:
        """Removes credentials and sensitive tokens from error messages before logging or raising."""
        from app.core.logging import redact_sensitive_text

        sanitized = text or ""
        if self._api_key and len(self._api_key) > 4:
            sanitized = sanitized.replace(self._api_key, "[REDACTED_API_KEY]")
        sanitized = redact_sensitive_text(sanitized)
        return sanitized[:240]

    def _validate_vector_values(self, vector: List[float], source_label: str = "vector") -> None:
        """Validates that all values in an embedding vector are numeric and finite."""
        if not vector or not isinstance(vector, list):
            raise InvalidResponseError(
                f"Embedding response for {source_label} is empty or not a list.",
                provider=self.provider_name,
            )
        for i, val in enumerate(vector):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                raise InvalidResponseError(
                    f"Non-finite or non-numeric vector component detected at index {i} in {source_label}.",
                    provider=self.provider_name,
                )

    def _raise_for_status(self, resp: httpx.Response, target_model: str, operation: str) -> None:
        """Maps HTTP error statuses to categorized AIProviderError exceptions."""
        detail = self._sanitize_error_text(getattr(resp, "text", ""))
        code = resp.status_code

        if code in (401, 403):
            raise ProviderAuthenticationError(
                f"NVIDIA {operation} authentication failed (HTTP {code}). Verify NVIDIA_API_KEY.",
                provider=self.provider_name,
                status_code=code,
            )
        if code == 404:
            raise ModelNotFoundError(
                f"NVIDIA model '{target_model}' was not found or is unavailable for {operation} (HTTP 404).",
                provider=self.provider_name,
            )
        if code == 429:
            raise RateLimitedError(
                f"NVIDIA {operation} rate limit or free-tier quota exceeded (HTTP 429). {detail}".strip(),
                provider=self.provider_name,
            )
        if 500 <= code < 600:
            raise ProviderServerError(
                f"NVIDIA {operation} server error (HTTP {code}): {detail}",
                provider=self.provider_name,
                status_code=code,
            )
        if code in (400, 422):
            lower = detail.lower()
            if "content safety" in lower or "safety screening" in lower:
                raise ContentSafetyRejectedError(
                    f"NVIDIA {operation} rejected input by content safety screening (HTTP {code}): {detail}",
                    provider=self.provider_name,
                )
            if "context" in lower or "token" in lower or "length" in lower:
                raise ContextLengthExceededError(
                    f"NVIDIA {operation} input exceeded context limit (HTTP {code}): {detail}",
                    provider=self.provider_name,
                )
            raise InvalidResponseError(
                f"NVIDIA {operation} rejected request payload (HTTP {code}): {detail}",
                provider=self.provider_name,
            )
        raise InvalidResponseError(
            f"NVIDIA {operation} returned unexpected HTTP {code}: {detail}",
            provider=self.provider_name,
        )

    def _compute_backoff(self, attempt: int, resp: Optional[httpx.Response] = None) -> float:
        """Computes bounded exponential backoff, honoring numeric Retry-After headers when small."""
        base_delay = self._retry_backoff_seconds * (2 ** attempt)
        if resp is not None:
            headers = getattr(resp, "headers", None) or {}
            retry_after = headers.get("Retry-After") or headers.get("retry-after")
            if retry_after:
                try:
                    parsed = float(retry_after)
                    if 0 < parsed <= 10.0:
                        return parsed
                except ValueError:
                    pass
        return min(base_delay, 8.0)

    async def _post_with_retry(
        self,
        url: str,
        payload: Dict[str, Any],
        target_model: str,
        operation: str,
    ) -> httpx.Response:
        """
        Executes a POST request with bounded exponential-backoff retries
        for transient network, timeout, 429, and 5xx errors only.
        """
        self._require_api_key()
        last_error: Optional[Exception] = None

        for attempt in range(self._max_retries + 1):
            try:
                async with self._get_semaphore():
                    resp = await self._client.post(url, json=payload)
            except httpx.ConnectTimeout as ct:
                last_error = ProviderTimeoutError(
                    f"NVIDIA {operation} connection timed out after {self._connect_timeout_seconds}s.",
                    provider=self.provider_name,
                )
                cause = ct
            except (httpx.ReadTimeout, httpx.TimeoutException) as rt:
                last_error = ProviderTimeoutError(
                    f"NVIDIA {operation} request timed out after {self._timeout_seconds}s.",
                    provider=self.provider_name,
                )
                cause = rt
            except httpx.ConnectError as ce:
                last_error = ProviderConnectionError(
                    f"Could not connect to NVIDIA API for {operation}.",
                    provider=self.provider_name,
                )
                cause = ce
            except Exception as ex:
                last_error = ProviderConnectionError(
                    f"Network failure during NVIDIA {operation}: {type(ex).__name__}",
                    provider=self.provider_name,
                )
                cause = ex
            else:
                if resp.status_code == 200:
                    return resp

                # Non-retryable client/auth/model errors raise immediately
                if resp.status_code not in (429,) and not (500 <= resp.status_code < 600):
                    self._raise_for_status(resp, target_model, operation)

                # Retryable 429 or 5xx
                if attempt >= self._max_retries:
                    self._raise_for_status(resp, target_model, operation)

                delay = self._compute_backoff(attempt, resp=resp)
                logger.warning(
                    "NVIDIA %s returned HTTP %s (model=%s, attempt=%d/%d); retrying in %.2fs",
                    operation,
                    resp.status_code,
                    target_model,
                    attempt + 1,
                    self._max_retries + 1,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            if attempt >= self._max_retries:
                raise last_error from cause

            delay = self._compute_backoff(attempt)
            logger.warning(
                "NVIDIA %s transient error (%s, model=%s, attempt=%d/%d); retrying in %.2fs",
                operation,
                type(last_error).__name__,
                target_model,
                attempt + 1,
                self._max_retries + 1,
                delay,
            )
            if delay > 0:
                await asyncio.sleep(delay)

        raise last_error  # pragma: no cover

    async def check_health(self) -> ProviderHealth:
        """
        Verifies configuration and NVIDIA NIM model catalog availability via GET /models
        without invoking paid/rate-limited inference endpoints.
        """
        if not self._api_key:
            return ProviderHealth(
                provider=self.provider_name,
                is_available=False,
                status=HealthStatus.NOT_CONFIGURED,
                error_message="NVIDIA_API_KEY is not configured.",
            )

        start_t = time.perf_counter()
        try:
            resp = await self._client.get("/models")
            latency_ms = (time.perf_counter() - start_t) * 1000

            if resp.status_code in (401, 403):
                return ProviderHealth(
                    provider=self.provider_name,
                    is_available=False,
                    status=HealthStatus.AUTHENTICATION_FAILED,
                    latency_ms=round(latency_ms, 2),
                    error_message=f"Authentication failed (HTTP {resp.status_code}). Check NVIDIA_API_KEY.",
                )

            if resp.status_code == 429:
                return ProviderHealth(
                    provider=self.provider_name,
                    is_available=False,
                    status=HealthStatus.SERVER_UNAVAILABLE,
                    latency_ms=round(latency_ms, 2),
                    error_message="NVIDIA API rate limit reached during health check (HTTP 429).",
                )

            if resp.status_code != 200:
                logger.warning(
                    "NVIDIA /models health check returned HTTP %s: %s",
                    resp.status_code,
                    self._sanitize_error_text(resp.text),
                )
                return ProviderHealth(
                    provider=self.provider_name,
                    is_available=False,
                    status=HealthStatus.INVALID_RESPONSE,
                    latency_ms=round(latency_ms, 2),
                    error_message=f"NVIDIA /models returned HTTP {resp.status_code}.",
                )

            data = resp.json()
            models_data = data.get("data", [])
            model_ids = [m.get("id", "") for m in models_data if isinstance(m, dict) and m.get("id")]
            lower_ids = {m.lower() for m in model_ids}

            has_gen = self._chat_model.lower() in lower_ids
            has_embed = self._embedding_model.lower() in lower_ids
            # Reranking NIMs are served on ai.api.nvidia.com/v1/retrieval/... and are not always listed in /v1/models
            has_rerank = (
                self._rerank_model.lower() in lower_ids
                or bool(self._rerank_model and self._resolve_rerank_url(self._rerank_model))
            )

            if not has_gen:
                return ProviderHealth(
                    provider=self.provider_name,
                    is_available=True,
                    status=HealthStatus.GENERATION_MODEL_MISSING,
                    has_generation_model=False,
                    has_embedding_model=has_embed,
                    has_rerank_model=has_rerank,
                    latency_ms=round(latency_ms, 2),
                    available_models=model_ids[:20],
                    error_message=f"Configured chat model '{self._chat_model}' was not found in NVIDIA model catalog.",
                )

            if not has_embed:
                return ProviderHealth(
                    provider=self.provider_name,
                    is_available=True,
                    status=HealthStatus.EMBEDDING_MODEL_MISSING,
                    has_generation_model=True,
                    has_embedding_model=False,
                    has_rerank_model=has_rerank,
                    latency_ms=round(latency_ms, 2),
                    available_models=model_ids[:20],
                    error_message=f"Configured embedding model '{self._embedding_model}' was not found in NVIDIA model catalog.",
                )

            return ProviderHealth(
                provider=self.provider_name,
                is_available=True,
                status=HealthStatus.CONNECTED,
                has_generation_model=True,
                has_embedding_model=True,
                has_rerank_model=has_rerank,
                latency_ms=round(latency_ms, 2),
                available_models=[
                    self._chat_model,
                    self._embedding_model,
                    self._rerank_model,
                ],
            )
        except (httpx.ConnectTimeout, httpx.ReadTimeout):
            latency_ms = (time.perf_counter() - start_t) * 1000
            return ProviderHealth(
                provider=self.provider_name,
                is_available=False,
                status=HealthStatus.REQUEST_TIMED_OUT,
                latency_ms=round(latency_ms, 2),
                error_message=f"Connection to NVIDIA API timed out after {self._connect_timeout_seconds}s.",
            )
        except httpx.ConnectError:
            latency_ms = (time.perf_counter() - start_t) * 1000
            return ProviderHealth(
                provider=self.provider_name,
                is_available=False,
                status=HealthStatus.SERVER_UNAVAILABLE,
                latency_ms=round(latency_ms, 2),
                error_message="Could not connect to NVIDIA API endpoint.",
            )
        except Exception as ex:
            latency_ms = (time.perf_counter() - start_t) * 1000
            return ProviderHealth(
                provider=self.provider_name,
                is_available=False,
                status=HealthStatus.UNKNOWN_FAILURE,
                latency_ms=round(latency_ms, 2),
                error_message=f"NVIDIA health check failed: {type(ex).__name__}",
            )

    async def generate_chat(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
    ) -> GenerationResult:
        """Executes a non-streaming OpenAI-compatible chat completion via POST /chat/completions."""
        target_model = (model or self._chat_model).strip()
        payload_messages: List[Dict[str, str]] = []

        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})

        for msg in messages:
            payload_messages.append(msg.to_dict())

        if not payload_messages:
            raise InvalidResponseError(
                "Cannot generate chat completion with empty message list.",
                provider=self.provider_name,
            )

        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": payload_messages,
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        start_t = time.perf_counter()
        resp = await self._post_with_retry("/chat/completions", payload, target_model, "chat")
        duration = time.perf_counter() - start_t

        try:
            data = resp.json()
        except Exception as ex:
            raise InvalidResponseError(
                f"Failed to parse NVIDIA chat JSON response: {ex}",
                provider=self.provider_name,
            ) from ex

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise InvalidResponseError(
                "NVIDIA chat response returned empty choices list.",
                provider=self.provider_name,
            )

        first_choice = choices[0] if isinstance(choices[0], dict) else {}
        message_obj = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}
        content = message_obj.get("content")
        reasoning_fallback = message_obj.get("reasoning_content") or message_obj.get("reasoning")
        refusal = message_obj.get("refusal")

        if (not isinstance(content, str) or not content.strip()) and isinstance(reasoning_fallback, str) and reasoning_fallback.strip():
            logger.info(
                "NVIDIA chat response had empty content; using reasoning_content fallback (model=%s, finish_reason=%s).",
                target_model,
                first_choice.get("finish_reason"),
            )
            content = reasoning_fallback.strip()

        if (not isinstance(content, str) or not content.strip()) and isinstance(refusal, str) and refusal.strip():
            raise ContentSafetyRejectedError(
                f"NVIDIA chat response refused request: {refusal.strip()[:200]}",
                provider=self.provider_name,
                status_code=400,
            )

        if not isinstance(content, str) or not content.strip():
            logger.warning(
                "NVIDIA chat diagnostic: top_level_keys=%s, "
                "choice_keys=%s, message_keys=%s, "
                "content_type=%s, reasoning_content_present=%s, "
                "reasoning_present=%s, refusal_present=%s, "
                "finish_reason=%s, usage=%s",
                list(data.keys()),
                list(first_choice.keys()),
                list(message_obj.keys()),
                type(content).__name__,
                bool(message_obj.get("reasoning_content")),
                bool(message_obj.get("reasoning")),
                bool(message_obj.get("refusal")),
                first_choice.get("finish_reason"),
                data.get("usage"),
            )
            raise InvalidResponseError(
                "NVIDIA chat response returned empty message content.",
                provider=self.provider_name,
            )

        import re
        if "<think>" in content and "</think>" in content:
            stripped = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            if stripped:
                content = stripped

        usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        prompt_tokens = int(usage_obj.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage_obj.get("completion_tokens", 0) or 0)
        total_tokens = int(usage_obj.get("total_tokens", prompt_tokens + completion_tokens) or 0)

        logger.info(
            "NVIDIA chat completed (model=%s, tokens=%d, duration=%.2fs)",
            target_model,
            total_tokens,
            duration,
        )

        return GenerationResult(
            content=content,
            provider=self.provider_name,
            model=data.get("model") or target_model,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            ),
            duration_seconds=round(duration, 3),
            finish_reason=first_choice.get("finish_reason", "stop"),
            raw_response={"id": data.get("id"), "finish_reason": first_choice.get("finish_reason")},
        )

    async def generate_embedding(
        self,
        text: str,
        model: Optional[str] = None,
        input_type: str = "query",
    ) -> EmbeddingResult:
        """Computes dense vector embedding for a single input string via POST /embeddings."""
        if not text or not text.strip():
            raise InvalidResponseError(
                "Cannot generate embedding for empty or whitespace-only text.",
                provider=self.provider_name,
            )

        batch_res = await self.generate_embeddings_batch(
            [text],
            model=model,
            input_type=input_type,
        )
        if not batch_res:
            raise InvalidResponseError(
                "NVIDIA returned no embedding vector for input text.",
                provider=self.provider_name,
            )
        return batch_res[0]

    async def generate_embeddings_batch(
        self,
        texts: List[str],
        model: Optional[str] = None,
        input_type: str = "passage",
    ) -> List[EmbeddingResult]:
        """Computes dense vector embeddings for a batch of inputs via POST /embeddings."""
        if not texts:
            return []

        if input_type not in ("query", "passage"):
            raise InvalidResponseError(
                f"Invalid NVIDIA embedding input_type '{input_type}'. Expected 'query' or 'passage'.",
                provider=self.provider_name,
            )

        target_model = (model or self._embedding_model).strip()
        cleaned_texts = [t.strip() for t in texts]
        for i, t in enumerate(cleaned_texts):
            if not t:
                raise InvalidResponseError(
                    f"Embedding batch item at index {i} is empty.",
                    provider=self.provider_name,
                )

        payload: Dict[str, Any] = {
            "model": target_model,
            "input": cleaned_texts,
            "input_type": input_type,
            "encoding_format": "float",
            "truncate": "END",
        }

        resp = await self._post_with_retry("/embeddings", payload, target_model, "embedding")

        try:
            data = resp.json()
        except Exception as ex:
            raise InvalidResponseError(
                f"Failed to parse NVIDIA embedding JSON response: {ex}",
                provider=self.provider_name,
            ) from ex

        items = data.get("data")
        if not isinstance(items, list) or not items:
            raise InvalidResponseError(
                "NVIDIA returned empty or missing embedding data list.",
                provider=self.provider_name,
            )

        if len(items) != len(cleaned_texts):
            raise InvalidResponseError(
                f"Mismatch between input count ({len(cleaned_texts)}) and returned embeddings ({len(items)}).",
                provider=self.provider_name,
            )

        # Sort by index if present to preserve input order deterministically
        sorted_items = sorted(
            items,
            key=lambda item: item.get("index", 0) if isinstance(item, dict) else 0,
        )

        expected_dim: Optional[int] = None
        results: List[EmbeddingResult] = []
        for idx, item in enumerate(sorted_items):
            if not isinstance(item, dict):
                raise InvalidResponseError(
                    f"Malformed embedding item at index {idx}.",
                    provider=self.provider_name,
                )
            vec = item.get("embedding")
            self._validate_vector_values(vec, f"chunk_{idx}")
            dim = len(vec)
            if expected_dim is None:
                expected_dim = dim
            elif dim != expected_dim:
                raise InvalidResponseError(
                    f"Inconsistent vector dimensions in batch: expected {expected_dim}, got {dim} at index {idx}.",
                    provider=self.provider_name,
                )

            results.append(
                EmbeddingResult(
                    embedding=[float(v) for v in vec],
                    provider=self.provider_name,
                    model=data.get("model") or target_model,
                    dimension=dim,
                )
            )

        logger.info(
            "NVIDIA embeddings generated (model=%s, count=%d, dim=%d, input_type=%s)",
            target_model,
            len(results),
            expected_dim or 0,
            input_type,
        )
        return results

    async def rerank(
        self,
        query: str,
        passages: List[str],
        model: Optional[str] = None,
        top_n: Optional[int] = None,
    ) -> RerankResult:
        """
        Reranks candidate passages against query using NVIDIA NeMo Retriever Reranking NIM.
        Returns items ordered descending by relevance logit score.
        """
        target_model = (model or self._rerank_model).strip()
        if not passages:
            return RerankResult(items=[], provider=self.provider_name, model=target_model)

        if not query or not query.strip():
            raise InvalidResponseError(
                "Cannot rerank passages with an empty query.",
                provider=self.provider_name,
            )

        cleaned_passages = [p.strip() if p and p.strip() else " " for p in passages]
        rerank_url = self._resolve_rerank_url(target_model)
        payload: Dict[str, Any] = {
            "model": target_model,
            "query": {"text": query.strip()},
            "passages": [{"text": p} for p in cleaned_passages],
            "truncate": "END",
        }

        start_t = time.perf_counter()
        resp = await self._post_with_retry(rerank_url, payload, target_model, "rerank")
        duration = time.perf_counter() - start_t

        try:
            data = resp.json()
        except Exception as ex:
            raise InvalidResponseError(
                f"Failed to parse NVIDIA rerank JSON response: {ex}",
                provider=self.provider_name,
            ) from ex

        rankings = data.get("rankings")
        if not isinstance(rankings, list) or not rankings:
            raise InvalidResponseError(
                "NVIDIA rerank response returned empty or missing 'rankings' list.",
                provider=self.provider_name,
            )

        parsed_items: List[RerankResultItem] = []
        seen_indices = set()
        for entry in rankings:
            if not isinstance(entry, dict) or "index" not in entry:
                raise InvalidResponseError(
                    "Malformed ranking entry in NVIDIA rerank response.",
                    provider=self.provider_name,
                )
            idx = entry.get("index")
            raw_score = entry.get("logit", entry.get("score"))
            if not isinstance(idx, int) or idx < 0 or idx >= len(cleaned_passages):
                raise InvalidResponseError(
                    f"Out-of-range ranking index '{idx}' for {len(cleaned_passages)} passages.",
                    provider=self.provider_name,
                )
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not math.isfinite(raw_score):
                raise InvalidResponseError(
                    f"Non-finite or invalid rerank score for index {idx}.",
                    provider=self.provider_name,
                )
            if idx in seen_indices:
                continue
            seen_indices.add(idx)
            parsed_items.append(
                RerankResultItem(
                    index=idx,
                    logit=float(raw_score),
                    text=passages[idx],
                )
            )

        parsed_items.sort(key=lambda item: item.logit, reverse=True)
        if top_n is not None and top_n >= 0:
            parsed_items = parsed_items[:top_n]

        usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        prompt_tokens = int(usage_obj.get("prompt_tokens", 0) or 0)

        logger.info(
            "NVIDIA rerank completed (model=%s, candidates=%d, returned=%d, duration=%.2fs)",
            target_model,
            len(passages),
            len(parsed_items),
            duration,
        )

        return RerankResult(
            items=parsed_items,
            provider=self.provider_name,
            model=target_model,
            duration_seconds=round(duration, 3),
            prompt_tokens=prompt_tokens,
        )
