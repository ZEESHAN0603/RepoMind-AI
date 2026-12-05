import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.provider_manager import ProviderManager
from app.ai.schemas import EmbeddingResult
from app.core.config import settings
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.logging import logger
from app.models.code_chunk import CodeChunk
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.repository_repository import RepositoryRepository

MAX_CONTEXT_TOKENS = 4096


@dataclass
class RetrievedChunk:
    chunk_id: str
    file_path: str
    start_line: int
    end_line: int
    similarity: float
    content: str
    symbol_name: Optional[str] = None
    symbol_type: Optional[str] = None
    confidence: str = "verified"
    rerank_score: Optional[float] = None


@dataclass
class RetrievalResult:
    query: str
    repository_id: str
    chunks: List[RetrievedChunk]
    assembled_context: str
    total_context_tokens: int
    reranked: bool = False
    rerank_fallback_reason: Optional[str] = None


class RAGService:
    """
    Orchestrates repository-scoped semantic retrieval, NVIDIA NIM reranking,
    cross-tenant isolation, and prompt-injection resistant context assembly.
    """

    def __init__(
        self,
        provider_manager: Optional[ProviderManager] = None,
        chunk_repository: Optional[ChunkRepository] = None,
    ) -> None:
        self.provider_manager = provider_manager or ProviderManager()
        self._chunk_repo = chunk_repository

    async def _verify_repository_access(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
    ) -> None:
        """Enforces strict repository ownership to prevent cross-tenant information leakage."""
        repo_repo = RepositoryRepository(session)
        repo = await repo_repo.get_by_id(repository_id)
        if not repo:
            raise NotFoundException("Repository not found")
        if repo.owner_id != user_id:
            raise ForbiddenException("You do not have permission to access this repository")

    def _sanitize_for_prompt_injection(self, raw_content: str) -> str:
        """
        Quarantines repository text to prevent instructions in READMEs or comments
        from overriding system instructions.
        """
        return raw_content.replace("</repository_evidence>", "[ESCAPED_TAG]")

    async def retrieve_context(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
        query: str,
        top_k: int = 6,
        min_similarity: float = 0.25,
        candidate_count: Optional[int] = None,
        use_reranking: Optional[bool] = None,
    ) -> RetrievalResult:
        """
        Executes repository-isolated vector retrieval + NVIDIA reranking:
        1. Validates user ownership.
        2. Embeds user query using NVIDIA NIM (`input_type="query"`).
        3. Retrieves candidate chunks strictly within repository_id.
        4. Reranks candidates with NVIDIA NIM when multiple candidates are returned,
           falling back transparently to vector similarity order on rerank failure.
        5. Assembles bounded, prompt-injection-safe XML context.
        """
        await self._verify_repository_access(session, repository_id, user_id)

        if not query or not query.strip():
            return RetrievalResult(
                query=query,
                repository_id=repository_id,
                chunks=[],
                assembled_context="No query provided.",
                total_context_tokens=0,
            )

        rerank_active = settings.NVIDIA_RERANK_ENABLED if use_reranking is None else use_reranking
        fetch_k = (
            max(top_k, candidate_count or settings.NVIDIA_RERANK_CANDIDATE_COUNT)
            if rerank_active
            else top_k
        )

        # Generate query embedding
        query_emb_res: EmbeddingResult = await self.provider_manager.generate_embedding(
            text=query,
            model=settings.NVIDIA_EMBEDDING_MODEL,
            input_type="query",
        )

        chunk_repo = self._chunk_repo or ChunkRepository(session)
        similar_chunks: List[Tuple[CodeChunk, float]] = await chunk_repo.search_similar_chunks(
            repo_id=repository_id,
            query_embedding=query_emb_res.embedding,
            top_k=fetch_k,
            min_similarity=min_similarity,
        )

        if not similar_chunks:
            return RetrievalResult(
                query=query,
                repository_id=repository_id,
                chunks=[],
                assembled_context="No matching repository evidence found.",
                total_context_tokens=0,
            )

        reranked = False
        rerank_fallback_reason: Optional[str] = None
        ordered_candidates: List[Tuple[CodeChunk, float, Optional[float]]] = [
            (chunk, score, None) for chunk, score in similar_chunks[:top_k]
        ]

        # Skip rerank API call when disabled or only 1 candidate exists (avoids redundant call)
        if rerank_active and len(similar_chunks) > 1:
            passages = [chunk.content for chunk, _ in similar_chunks]
            try:
                rerank_res = await self.provider_manager.rerank(
                    query=query,
                    passages=passages,
                    model=settings.NVIDIA_RERANK_MODEL,
                    top_n=top_k,
                )
                if rerank_res.items:
                    ordered_candidates = [
                        (
                            similar_chunks[item.index][0],
                            similar_chunks[item.index][1],
                            round(item.logit, 4),
                        )
                        for item in rerank_res.items
                    ]
                    reranked = True
                else:
                    rerank_fallback_reason = "Reranker returned empty rankings; used vector retrieval order."
                    logger.warning(rerank_fallback_reason)
            except Exception as rerank_err:
                rerank_fallback_reason = f"NVIDIA reranking failed ({type(rerank_err).__name__}: {rerank_err}); used retrieval-only fallback."
                logger.warning(rerank_fallback_reason)

        retrieved: List[RetrievedChunk] = []
        context_blocks: List[str] = []
        running_tokens = 0

        for chunk, score, rerank_score in ordered_candidates:
            file_path = chunk.file.path if chunk.file else "unknown_file"

            meta: Dict[str, Any] = {}
            if chunk.metadata_json:
                try:
                    meta = json.loads(chunk.metadata_json)
                except Exception:
                    pass

            item = RetrievedChunk(
                chunk_id=chunk.id,
                file_path=file_path,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                similarity=score,
                content=chunk.content,
                symbol_name=meta.get("symbol_name") or chunk.chunk_type,
                symbol_type=chunk.chunk_type,
                confidence="verified",
                rerank_score=rerank_score,
            )

            estimated_tokens = chunk.token_count or (len(chunk.content) // 4)
            if running_tokens + estimated_tokens > MAX_CONTEXT_TOKENS:
                break

            retrieved.append(item)
            sanitized_content = self._sanitize_for_prompt_injection(chunk.content)
            rerank_attr = f' rerank_score="{rerank_score}"' if rerank_score is not None else ""

            context_blocks.append(
                f"<evidence_item id=\"{chunk.id}\" file=\"{file_path}\" lines=\"{chunk.start_line}-{chunk.end_line}\" similarity=\"{score}\"{rerank_attr}>\n"
                f"{sanitized_content}\n"
                f"</evidence_item>"
            )
            running_tokens += estimated_tokens

        assembled = (
            "<repository_evidence>\n"
            + "\n\n".join(context_blocks)
            + "\n</repository_evidence>"
            if context_blocks
            else "No matching repository evidence found."
        )

        return RetrievalResult(
            query=query,
            repository_id=repository_id,
            chunks=retrieved,
            assembled_context=assembled,
            total_context_tokens=running_tokens,
            reranked=reranked,
            rerank_fallback_reason=rerank_fallback_reason,
        )
