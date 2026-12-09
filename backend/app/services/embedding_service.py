import json
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.exceptions import ContentSafetyRejectedError, InvalidResponseError
from app.ai.provider_manager import ProviderManager
from app.ai.schemas import EmbeddingResult
from app.core.config import settings
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.logging import logger
from app.models.code_chunk import CodeChunk
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.repository_repository import RepositoryRepository
from app.services.chunking_service import ChunkingService, CodeChunkData

EMBEDDING_BATCH_SIZE = 16


def _is_content_safety_rejection(exc: Exception) -> bool:
    if isinstance(exc, ContentSafetyRejectedError):
        return True
    if isinstance(exc, InvalidResponseError):
        msg = str(exc).lower()
        return "content safety" in msg or "safety screening" in msg
    return False


class EmbeddingService:
    """
    Orchestrates repository code chunking, vector embedding indexing, and safe
    re-embedding using NVIDIA NIM embedding models.
    """

    def __init__(
        self,
        provider_manager: Optional[ProviderManager] = None,
        chunking_service: Optional[ChunkingService] = None,
    ) -> None:
        self.provider_manager = provider_manager or ProviderManager()
        self.chunking_service = chunking_service or ChunkingService()

    async def _embed_items_resilient(
        self,
        items: List[Any],
        texts: List[str],
        model: str,
        repository_id: str,
    ) -> Tuple[List[Tuple[Any, EmbeddingResult]], List[Any]]:
        """
        Embeds a batch of items via NVIDIA NIM. If NVIDIA content safety screening
        rejects the batch (HTTP 422), binary-splits the batch to isolate and skip
        only the individually flagged item(s) without aborting valid chunks.
        """
        if not items:
            return [], []

        try:
            embeddings = await self.provider_manager.generate_embeddings_batch(
                texts=texts,
                model=model,
                input_type="passage",
            )
            return list(zip(items, embeddings)), []
        except Exception as exc:
            if not _is_content_safety_rejection(exc):
                raise

            if len(items) == 1:
                item = items[0]
                item_id = getattr(item, "id", None) or getattr(item, "file_id", "chunk")
                chunk_idx = getattr(item, "chunk_index", "?")
                logger.warning(
                    "Skipping chunk due to NVIDIA content safety screening (repo=%s, id=%s, chunk_index=%s)",
                    repository_id,
                    item_id,
                    chunk_idx,
                )
                return [], [item]

            mid = len(items) // 2
            left_ok, left_skipped = await self._embed_items_resilient(
                items=items[:mid],
                texts=texts[:mid],
                model=model,
                repository_id=repository_id,
            )
            right_ok, right_skipped = await self._embed_items_resilient(
                items=items[mid:],
                texts=texts[mid:],
                model=model,
                repository_id=repository_id,
            )
            return left_ok + right_ok, left_skipped + right_skipped

    async def index_repository_embeddings(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
        *,
        target_file_ids: Optional[Set[str]] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Extracts code chunks and computes dense embeddings via NVIDIA NIM,
        validating all batches before atomically replacing previous repository chunks
        (or only chunks for target_file_ids when running incrementally).
        """
        repo_repo = RepositoryRepository(session)
        chunk_repo = ChunkRepository(session)

        repo = await repo_repo.get_by_id(repository_id)
        if not repo:
            raise NotFoundException("Repository not found")
        if repo.owner_id != user_id:
            raise ForbiddenException("You do not have permission to access this repository")

        target_model = settings.NVIDIA_EMBEDDING_MODEL

        # 1. Generate code chunks
        raw_chunks: List[CodeChunkData] = await self.chunking_service.generate_chunks_for_repository(
            session=session,
            repository_id=repository_id,
            user_id=user_id,
        )
        if target_file_ids is not None:
            raw_chunks = [c for c in raw_chunks if c.file_id in target_file_ids]

        if not raw_chunks:
            logger.info("No code chunks generated for repository %s.", repository_id)
            if target_file_ids is not None:
                if target_file_ids:
                    await session.execute(
                        delete(CodeChunk).where(
                            CodeChunk.repository_id == repository_id,
                            CodeChunk.file_id.in_(list(target_file_ids)),
                        )
                    )
                    await session.flush()
            else:
                await chunk_repo.delete_chunks_by_repo(repository_id)
            if commit:
                await session.commit()
            return {
                "repository_id": repository_id,
                "chunks_indexed": 0,
                "chunks_skipped_safety": 0,
                "dimension": 0,
                "model": target_model,
            }

        # 2. Compute all new embeddings before modifying stored chunks
        chunk_entities: List[CodeChunk] = []
        skipped_safety = 0
        for start_idx in range(0, len(raw_chunks), EMBEDDING_BATCH_SIZE):
            batch_chunks = raw_chunks[start_idx : start_idx + EMBEDDING_BATCH_SIZE]
            batch_texts = [c.content for c in batch_chunks]
            embedded_pairs, skipped_items = await self._embed_items_resilient(
                items=batch_chunks,
                texts=batch_texts,
                model=target_model,
                repository_id=repository_id,
            )
            skipped_safety += len(skipped_items)

            for c_data, emb in embedded_pairs:
                chunk_entities.append(
                    CodeChunk(
                        repository_id=repository_id,
                        file_id=c_data.file_id,
                        symbol_id=c_data.symbol_id,
                        chunk_index=c_data.chunk_index,
                        chunk_type=c_data.chunk_type,
                        content=c_data.content,
                        start_line=c_data.start_line,
                        end_line=c_data.end_line,
                        token_count=c_data.token_count,
                        embedding_json=json.dumps(emb.embedding),
                        embedding_model=emb.model,
                        dimension=emb.dimension,
                        metadata_json=json.dumps(c_data.metadata),
                    )
                )

        # 3. Atomically replace previous chunks only after all NVIDIA batches succeed
        if target_file_ids is not None:
            if target_file_ids:
                await session.execute(
                    delete(CodeChunk).where(
                        CodeChunk.repository_id == repository_id,
                        CodeChunk.file_id.in_(list(target_file_ids)),
                    )
                )
                await session.flush()
        else:
            await chunk_repo.delete_chunks_by_repo(repository_id)
        if chunk_entities:
            await chunk_repo.save_chunks_batch(chunk_entities)

        if commit:
            await session.commit()
        sample_dim = chunk_entities[0].dimension if chunk_entities else settings.NVIDIA_EMBEDDING_DIMENSION

        logger.info(
            "Successfully indexed %d chunks for repo %s (skipped_safety=%d, dim=%d, model=%s)",
            len(chunk_entities),
            repository_id,
            skipped_safety,
            sample_dim,
            target_model,
        )

        return {
            "repository_id": repository_id,
            "chunks_indexed": len(chunk_entities),
            "chunks_skipped_safety": skipped_safety,
            "dimension": sample_dim,
            "model": target_model,
        }

    async def reembed_existing_chunks(
        self,
        session: AsyncSession,
        repository_id: str,
        batch_size: int = EMBEDDING_BATCH_SIZE,
    ) -> Dict[str, Any]:
        """
        Safely re-embeds existing persisted CodeChunk records in-place, preserving
        chunk IDs, repository IDs, file IDs, symbol IDs, line ranges, and metadata.
        Computes all new NVIDIA embeddings before committing any database updates,
        and isolates/removes individual chunks rejected by NVIDIA content safety
        so incompatible legacy vectors are never left mixed with NVIDIA vectors.
        """
        chunk_repo = ChunkRepository(session)
        target_model = settings.NVIDIA_EMBEDDING_MODEL

        existing_chunks: List[CodeChunk] = []
        offset = 0
        page_size = 500
        while True:
            page = await chunk_repo.list_chunks_by_repo(
                repo_id=repository_id,
                limit=page_size,
                offset=offset,
            )
            if not page:
                break
            existing_chunks.extend(page)
            if len(page) < page_size:
                break
            offset += page_size

        if not existing_chunks:
            return {
                "repository_id": repository_id,
                "chunks_reembedded": 0,
                "chunks_skipped_safety": 0,
                "dimension": 0,
                "model": target_model,
            }

        # Stage all new embeddings in memory before writing to the DB
        staged_updates: List[Tuple[CodeChunk, List[float], str, int]] = []
        skipped_ids: List[str] = []

        for start_idx in range(0, len(existing_chunks), batch_size):
            batch = existing_chunks[start_idx : start_idx + batch_size]
            texts = [chunk.content for chunk in batch]
            embedded_pairs, skipped_items = await self._embed_items_resilient(
                items=batch,
                texts=texts,
                model=target_model,
                repository_id=repository_id,
            )
            for chunk, emb in embedded_pairs:
                staged_updates.append((chunk, emb.embedding, emb.model, emb.dimension))
            for skipped_chunk in skipped_items:
                skipped_ids.append(skipped_chunk.id)

        for chunk, vec, model_name, dim in staged_updates:
            chunk.embedding_json = json.dumps(vec)
            chunk.embedding_model = model_name
            chunk.dimension = dim

        if skipped_ids:
            for start_idx in range(0, len(skipped_ids), 200):
                await chunk_repo.delete_chunks_by_ids(skipped_ids[start_idx : start_idx + 200])

        await session.commit()
        sample_dim = staged_updates[0][3] if staged_updates else settings.NVIDIA_EMBEDDING_DIMENSION

        logger.info(
            "Safely re-embedded %d existing chunks for repo %s (skipped_safety=%d, dim=%d, model=%s)",
            len(staged_updates),
            repository_id,
            len(skipped_ids),
            sample_dim,
            target_model,
        )

        return {
            "repository_id": repository_id,
            "chunks_reembedded": len(staged_updates),
            "chunks_skipped_safety": len(skipped_ids),
            "dimension": sample_dim,
            "model": target_model,
        }
