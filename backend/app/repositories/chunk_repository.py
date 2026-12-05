import json
import math
from typing import List, Optional, Tuple
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import logger
from app.models.code_chunk import CodeChunk


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Computes exact cosine similarity between two numeric vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0

    dot_product = 0.0
    norm_a = 0.0
    norm_b = 0.0

    for a, b in zip(vec_a, vec_b):
        dot_product += a * b
        norm_a += a * a
        norm_b += b * b

    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0

    return dot_product / (math.sqrt(norm_a) * math.sqrt(norm_b))


class ChunkRepository:
    """Data access repository for code chunks and vector search."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def save_chunks_batch(self, chunks: List[CodeChunk]) -> None:
        self.session.add_all(chunks)
        await self.session.flush()

    async def delete_chunks_by_repo(self, repo_id: str) -> None:
        await self.session.execute(
            delete(CodeChunk).where(CodeChunk.repository_id == repo_id)
        )
        await self.session.flush()

    async def delete_chunks_by_ids(self, chunk_ids: List[str]) -> None:
        if not chunk_ids:
            return
        await self.session.execute(
            delete(CodeChunk).where(CodeChunk.id.in_(chunk_ids))
        )
        await self.session.flush()

    async def count_chunks_by_repo(self, repo_id: str) -> int:
        query = select(func.count(CodeChunk.id)).where(CodeChunk.repository_id == repo_id)
        res = await self.session.execute(query)
        return res.scalar_one()

    async def count_incompatible_chunks(
        self,
        repo_id: str,
        expected_model: str,
        expected_dimension: int,
    ) -> int:
        """Counts chunks whose embedding model or vector dimension does not match the active model."""
        query = select(func.count(CodeChunk.id)).where(
            CodeChunk.repository_id == repo_id,
            or_(
                CodeChunk.embedding_model != expected_model,
                CodeChunk.dimension != expected_dimension,
            ),
        )
        res = await self.session.execute(query)
        return res.scalar_one()

    async def list_repo_ids_needing_reembedding(
        self,
        expected_model: str,
        expected_dimension: int,
    ) -> List[str]:
        """Returns distinct repository IDs containing chunks with mismatched model or dimension."""
        query = (
            select(CodeChunk.repository_id)
            .where(
                or_(
                    CodeChunk.embedding_model != expected_model,
                    CodeChunk.dimension != expected_dimension,
                )
            )
            .distinct()
        )
        res = await self.session.execute(query)
        return list(res.scalars().all())

    async def list_chunks_by_repo(
        self,
        repo_id: str,
        limit: int = 1000,
        offset: int = 0,
    ) -> List[CodeChunk]:
        query = (
            select(CodeChunk)
            .where(CodeChunk.repository_id == repo_id)
            .order_by(CodeChunk.chunk_index.asc())
            .offset(offset)
            .limit(limit)
        )
        res = await self.session.execute(query)
        return list(res.scalars().all())

    async def search_similar_chunks(
        self,
        repo_id: str,
        query_embedding: List[float],
        top_k: int = 8,
        min_similarity: float = 0.25,
        expected_model: Optional[str] = None,
    ) -> List[Tuple[CodeChunk, float]]:
        """
        Retrieves chunks strictly scoped to repo_id, ranks them by cosine similarity
        against query_embedding, and returns the top_k results above min_similarity.
        Skips vectors with mismatched dimensions or models to avoid mixing legacy
        embeddings with active NVIDIA vectors.
        """
        query = (
            select(CodeChunk)
            .options(selectinload(CodeChunk.file))
            .where(CodeChunk.repository_id == repo_id)
        )
        res = await self.session.execute(query)
        chunks = list(res.scalars().all())

        query_dim = len(query_embedding)
        scored_chunks: List[Tuple[CodeChunk, float]] = []
        skipped_incompatible = 0

        for chunk in chunks:
            if expected_model and chunk.embedding_model != expected_model:
                skipped_incompatible += 1
                continue

            chunk_vec = chunk.embedding_vector
            if not chunk_vec or len(chunk_vec) != query_dim:
                skipped_incompatible += 1
                continue

            sim = cosine_similarity(query_embedding, chunk_vec)
            if sim >= min_similarity:
                scored_chunks.append((chunk, round(sim, 4)))

        if skipped_incompatible:
            logger.warning(
                "Skipped %d incompatible/legacy code chunk(s) in repo %s (expected dim=%d, model=%s). Re-embedding required.",
                skipped_incompatible,
                repo_id,
                query_dim,
                expected_model or "any",
            )

        scored_chunks.sort(key=lambda x: x[1], reverse=True)
        return scored_chunks[:top_k]
