import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.provider_manager import ProviderManager
from app.ai.schemas import EmbeddingResult
from app.core.config import settings
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.logging import logger, redact_sensitive_text
from app.models.code_chunk import CodeChunk
from app.models.repository_document import RepositoryDocument
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.file_repository import FileRepository
from app.repositories.repository_repository import RepositoryRepository
from app.services.chunking_service import ChunkingService
from app.services.workspace_service import WorkspaceService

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
    total_indexed_chunks: int = 0
    retrieval_mode: str = "vector"  # "vector" | "keyword_fallback" | "unindexed" | "retrieval_error"
    retrieval_error: Optional[str] = None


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

    def _extract_query_keywords(self, query: str) -> List[str]:
        stopwords = {
            "the", "and", "for", "with", "this", "that", "what", "does", "how",
            "are", "from", "into", "about", "there", "where", "which", "tell",
            "explain", "show", "give", "find", "file", "files", "repo", "repository",
            "code", "codebase", "project", "please", "can", "you", "have", "has",
            "overall", "key", "implemented", "handling",
        }
        raw_tokens = re.findall(r"[a-zA-Z0-9_.\-/]+", (query or "").lower())
        tokens = [t.strip("./-_") for t in raw_tokens if len(t.strip("./-_")) >= 2]
        keywords = [t for t in tokens if t not in stopwords]
        return keywords or tokens

    async def _retrieve_from_workspace_and_docs(
        self,
        session: AsyncSession,
        repository_id: str,
        user_id: str,
        query: str,
        top_k: int,
    ) -> List[RetrievedChunk]:
        """
        Grounded fallback when a repository has 0 rows in code_chunks:
        reads matching eligible files from the on-disk workspace and/or stored
        repository documentation & file inventory so answers remain strictly
        grounded in actual repository artifacts.
        """
        file_repo = FileRepository(session)
        all_files = await file_repo.list_files_by_repo(repository_id)
        if not all_files:
            return []

        keywords = self._extract_query_keywords(query)
        q_lower = (query or "").lower()
        is_overview_query = any(
            w in q_lower
            for w in ("overview", "summary", "architecture", "structure", "component", "readme", "about", "stack", "project")
        )

        chunking_svc = ChunkingService()
        ws_service = WorkspaceService()
        ws_path = ws_service.get_repository_workspace_path(user_id, repository_id)

        candidates: List[Tuple[float, Any, str]] = []
        if ws_path.exists():
            for f in all_files:
                if not chunking_svc.should_index_file(f):
                    continue
                disk_file = ws_path / f.path
                if not disk_file.is_file():
                    continue
                try:
                    text = disk_file.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                if not text.strip():
                    continue

                fp_lower = f.path.lower()
                text_lower = text.lower()
                score = 0.0
                for kw in keywords:
                    if kw in fp_lower:
                        score += 0.6
                    if kw in text_lower:
                        score += 0.2
                if is_overview_query and (
                    "readme" in fp_lower
                    or fp_lower.endswith(("package.json", "requirements.txt", "pyproject.toml", "main.py", "app.py", "app.tsx", "index.ts", "server.js", "server.ts"))
                ):
                    score += 0.5
                if score > 0.0:
                    candidates.append((score, f, text))

        candidates.sort(key=lambda item: item[0], reverse=True)
        retrieved: List[RetrievedChunk] = []
        running_tokens = 0

        for score, f, text in candidates[:top_k]:
            lines = text.splitlines()
            snippet_lines = lines[:120]
            content = "\n".join(snippet_lines)
            est_tokens = max(1, len(content) // 4)
            if running_tokens + est_tokens > MAX_CONTEXT_TOKENS:
                break
            running_tokens += est_tokens
            retrieved.append(
                RetrievedChunk(
                    chunk_id=f"ws-{f.id}",
                    file_path=f.path,
                    start_line=1,
                    end_line=max(1, len(snippet_lines)),
                    similarity=round(min(0.95, score), 4),
                    content=content,
                    symbol_name=f.name,
                    symbol_type="file_section",
                    confidence="verified",
                )
            )

        if retrieved:
            return retrieved

        # If workspace on disk is absent, check generated RepositoryDocuments as grounded evidence
        doc_stmt = select(RepositoryDocument).where(RepositoryDocument.repository_id == repository_id)
        doc_res = await session.execute(doc_stmt)
        docs = list(doc_res.scalars().all())
        for doc in docs:
            if not doc.content or not doc.content.strip():
                continue
            doc_text = doc.content[:2400]
            est_tokens = max(1, len(doc_text) // 4)
            if running_tokens + est_tokens > MAX_CONTEXT_TOKENS:
                break
            running_tokens += est_tokens
            retrieved.append(
                RetrievedChunk(
                    chunk_id=f"doc-{doc.id}",
                    file_path=f"docs/{doc.doc_type}.md",
                    start_line=1,
                    end_line=max(1, len(doc_text.splitlines())),
                    similarity=0.5,
                    content=doc_text,
                    symbol_name=doc.title,
                    symbol_type="documentation",
                    confidence="verified",
                )
            )
            if len(retrieved) >= min(top_k, 3):
                break

        return retrieved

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

        chunk_repo = self._chunk_repo or ChunkRepository(session)
        total_chunks = await chunk_repo.count_chunks_by_repo(repository_id)
        if total_chunks == 0:
            ws_chunks = await self._retrieve_from_workspace_and_docs(
                session=session,
                repository_id=repository_id,
                user_id=user_id,
                query=query,
                top_k=top_k,
            )
            if ws_chunks:
                context_blocks = []
                total_tokens = 0
                for item in ws_chunks:
                    sanitized_content = self._sanitize_for_prompt_injection(item.content)
                    context_blocks.append(
                        f"<evidence_item id=\"{item.chunk_id}\" file=\"{item.file_path}\" lines=\"{item.start_line}-{item.end_line}\" similarity=\"{item.similarity}\">\n"
                        f"{sanitized_content}\n"
                        f"</evidence_item>"
                    )
                    total_tokens += max(1, len(item.content) // 4)
                return RetrievalResult(
                    query=query,
                    repository_id=repository_id,
                    chunks=ws_chunks,
                    assembled_context="<repository_evidence>\n" + "\n\n".join(context_blocks) + "\n</repository_evidence>",
                    total_context_tokens=total_tokens,
                    total_indexed_chunks=0,
                    retrieval_mode="keyword_fallback",
                )

            return RetrievalResult(
                query=query,
                repository_id=repository_id,
                chunks=[],
                assembled_context=(
                    "Repository has 0 indexed code chunks. "
                    "Indexing may still be in progress or embedding failed during ingestion."
                ),
                total_context_tokens=0,
                total_indexed_chunks=0,
                retrieval_mode="unindexed",
            )

        rerank_active = settings.NVIDIA_RERANK_ENABLED if use_reranking is None else use_reranking
        fetch_k = (
            max(top_k, candidate_count or settings.NVIDIA_RERANK_CANDIDATE_COUNT)
            if rerank_active
            else top_k
        )

        similar_chunks: List[Tuple[CodeChunk, float]] = []
        retrieval_mode = "vector"
        embedding_error: Optional[str] = None

        try:
            query_emb_res: EmbeddingResult = await self.provider_manager.generate_embedding(
                text=query,
                model=settings.NVIDIA_EMBEDDING_MODEL,
                input_type="query",
            )
            similar_chunks = await chunk_repo.search_similar_chunks(
                repo_id=repository_id,
                query_embedding=query_emb_res.embedding,
                top_k=fetch_k,
                min_similarity=min_similarity,
            )
        except Exception as emb_err:
            embedding_error = redact_sensitive_text(f"{type(emb_err).__name__}: {emb_err}")
            logger.warning("Query embedding failed for repo %s (%s); trying keyword fallback.", repository_id, embedding_error)

        # Fallback 1: keyword & filename matching (e.g. README.md, package.json, exact symbols)
        if not similar_chunks:
            kw_chunks = await chunk_repo.search_chunks_by_keywords_or_filename(
                repo_id=repository_id,
                query=query,
                top_k=fetch_k,
            )
            if kw_chunks:
                similar_chunks = kw_chunks
                retrieval_mode = "keyword_fallback"

        # Fallback 2: relaxed vector similarity threshold if strict threshold returned nothing
        if not similar_chunks and embedding_error is None and min_similarity > 0.05:
            similar_chunks = await chunk_repo.search_similar_chunks(
                repo_id=repository_id,
                query_embedding=query_emb_res.embedding,
                top_k=fetch_k,
                min_similarity=0.05,
            )

        if not similar_chunks:
            if embedding_error:
                return RetrievalResult(
                    query=query,
                    repository_id=repository_id,
                    chunks=[],
                    assembled_context=f"Repository retrieval failed: {embedding_error}",
                    total_context_tokens=0,
                    total_indexed_chunks=total_chunks,
                    retrieval_mode="retrieval_error",
                    retrieval_error=embedding_error,
                )
            return RetrievalResult(
                query=query,
                repository_id=repository_id,
                chunks=[],
                assembled_context="No matching repository evidence found.",
                total_context_tokens=0,
                total_indexed_chunks=total_chunks,
                retrieval_mode=retrieval_mode,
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
                rerank_fallback_reason = redact_sensitive_text(
                    f"NVIDIA reranking failed ({type(rerank_err).__name__}: {rerank_err}); used retrieval-only fallback."
                )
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
            total_indexed_chunks=total_chunks,
            retrieval_mode=retrieval_mode,
            retrieval_error=embedding_error,
        )
