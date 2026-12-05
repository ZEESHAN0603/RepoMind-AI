from abc import ABC, abstractmethod
from typing import List, Optional

from app.ai.schemas import (
    ChatMessage,
    EmbeddingResult,
    GenerationResult,
    ProviderHealth,
    RerankResult,
)


class BaseLLMProvider(ABC):
    """Abstract interface defining required capabilities for any AI generation, embedding, and reranking provider."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Identifier for the provider (e.g. 'nvidia')."""
        pass

    @abstractmethod
    async def generate_chat(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
    ) -> GenerationResult:
        """Executes a chat completion request and returns standardized GenerationResult."""
        pass

    @abstractmethod
    async def generate_embedding(
        self,
        text: str,
        model: Optional[str] = None,
        input_type: str = "query",
    ) -> EmbeddingResult:
        """Computes dense vector embeddings for input text."""
        pass

    @abstractmethod
    async def generate_embeddings_batch(
        self,
        texts: List[str],
        model: Optional[str] = None,
        input_type: str = "passage",
    ) -> List[EmbeddingResult]:
        """Computes dense vector embeddings for a batch of input texts."""
        pass

    @abstractmethod
    async def rerank(
        self,
        query: str,
        passages: List[str],
        model: Optional[str] = None,
        top_n: Optional[int] = None,
    ) -> RerankResult:
        """Reranks candidate passages against a query and returns ordered relevance scores."""
        pass

    @abstractmethod
    async def check_health(self) -> ProviderHealth:
        """Verifies API connectivity, credentials, latency, and configured model availability."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Releases underlying HTTP client connection resources."""
        pass
