import re
from typing import Dict, List, Optional

from app.ai.base import BaseLLMProvider
from app.ai.nvidia_provider import NvidiaProvider
from app.ai.schemas import (
    ChatMessage,
    EmbeddingResult,
    GenerationResult,
    ProviderHealth,
    RerankResult,
)
from app.core.logging import logger

# Regex patterns and replacements for redacting sensitive values before external API dispatch
REDACTION_RULES = [
    # Key-value secret assignments: api_key = "...", token = "..."
    (re.compile(r'(?i)(api[_-]?key|secret|password|token|bearer|auth)["\']?\s*[:=]\s*["\']?[^\s,"\'\}]+', re.IGNORECASE), r'\1: [REDACTED_SECRET]'),
    # Database connection URLs with embedded passwords (e.g. postgresql://user:pass@host:port/db)
    (re.compile(r'://([^:]+):([^@]+)@', re.IGNORECASE), r'://\1:[REDACTED_SECRET]@'),
    # GitHub personal access tokens
    (re.compile(r'ghp_[A-Za-z0-9_]{30,}', re.IGNORECASE), '[REDACTED_SECRET]'),
    # NVIDIA API keys
    (re.compile(r'nvapi-[A-Za-z0-9_-]{10,}', re.IGNORECASE), '[REDACTED_SECRET]'),
    # JWT tokens
    (re.compile(r'eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._-]{10,}', re.IGNORECASE), '[REDACTED_SECRET]'),
]


class ProviderManager:
    """
    Centralized AI coordinator routing all chat, embedding, and reranking
    operations through NVIDIA NIM with credential redaction.
    """

    def __init__(self, nvidia_provider: Optional[BaseLLMProvider] = None) -> None:
        self._nvidia: BaseLLMProvider = nvidia_provider or NvidiaProvider()

    @property
    def primary_provider(self) -> BaseLLMProvider:
        return self._nvidia

    async def close(self) -> None:
        await self._nvidia.close()

    def sanitize_text(self, text: str) -> str:
        """Redacts obvious tokens, secrets, and API credentials before sending content to NVIDIA NIM."""
        sanitized = text
        for pattern, replacement in REDACTION_RULES:
            sanitized = pattern.sub(replacement, sanitized)
        return sanitized

    async def generate_chat(
        self,
        messages: List[ChatMessage],
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        model_override: Optional[str] = None,
    ) -> GenerationResult:
        """Dispatches chat generation to NVIDIA NIM with secret redaction."""
        sanitized_messages = [
            ChatMessage(role=m.role, content=self.sanitize_text(m.content))
            for m in messages
        ]
        sanitized_system = self.sanitize_text(system_prompt) if system_prompt else None

        logger.info("Dispatching chat generation to provider '%s'", self._nvidia.provider_name)
        return await self._nvidia.generate_chat(
            messages=sanitized_messages,
            model=model_override,
            system_prompt=sanitized_system,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def generate_embedding(
        self,
        text: str,
        model: Optional[str] = None,
        input_type: str = "query",
    ) -> EmbeddingResult:
        """Generates a dense vector embedding via NVIDIA NIM."""
        return await self._nvidia.generate_embedding(
            text=self.sanitize_text(text),
            model=model,
            input_type=input_type,
        )

    async def generate_embeddings_batch(
        self,
        texts: List[str],
        model: Optional[str] = None,
        input_type: str = "passage",
    ) -> List[EmbeddingResult]:
        """Generates dense vector embeddings for a batch of texts via NVIDIA NIM."""
        sanitized_texts = [self.sanitize_text(t) for t in texts]
        return await self._nvidia.generate_embeddings_batch(
            texts=sanitized_texts,
            model=model,
            input_type=input_type,
        )

    async def rerank(
        self,
        query: str,
        passages: List[str],
        model: Optional[str] = None,
        top_n: Optional[int] = None,
    ) -> RerankResult:
        """Reranks candidate passages against a query via NVIDIA NIM."""
        sanitized_passages = [self.sanitize_text(p) for p in passages]
        return await self._nvidia.rerank(
            query=self.sanitize_text(query),
            passages=sanitized_passages,
            model=model,
            top_n=top_n,
        )

    async def check_health(self) -> Dict[str, ProviderHealth]:
        """Runs health checks on the NVIDIA NIM provider."""
        nvidia_health = await self._nvidia.check_health()
        return {"nvidia": nvidia_health}
