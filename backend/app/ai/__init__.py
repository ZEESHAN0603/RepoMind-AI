"""
AI and LLM Provider Abstraction Package (NVIDIA NIM).
"""

from app.ai.base import BaseLLMProvider
from app.ai.exceptions import (
    AIProviderError,
    ContentSafetyRejectedError,
    ContextLengthExceededError,
    InvalidResponseError,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderErrorCategory,
    ProviderResponseError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    QuotaExceededError,
    RateLimitedError,
)
from app.ai.nvidia_provider import NvidiaProvider
from app.ai.provider_manager import ProviderManager
from app.ai.schemas import (
    BatchEmbeddingResult,
    ChatMessage,
    EmbeddingResult,
    GenerationResult,
    HealthStatus,
    ProviderHealth,
    ProviderType,
    RerankResult,
    RerankResultItem,
    TokenUsage,
)

__all__ = [
    "BaseLLMProvider",
    "NvidiaProvider",
    "ProviderManager",
    "ChatMessage",
    "GenerationResult",
    "EmbeddingResult",
    "BatchEmbeddingResult",
    "RerankResult",
    "RerankResultItem",
    "ProviderHealth",
    "ProviderType",
    "HealthStatus",
    "TokenUsage",
    "AIProviderError",
    "ProviderErrorCategory",
    "ProviderAuthenticationError",
    "ProviderConnectionError",
    "ProviderTimeoutError",
    "ModelNotFoundError",
    "InvalidResponseError",
    "RateLimitedError",
    "ProviderServerError",
    "QuotaExceededError",
    "ContextLengthExceededError",
    "ContentSafetyRejectedError",
    "ProviderResponseError",
    "ProviderUnavailableError",
]
