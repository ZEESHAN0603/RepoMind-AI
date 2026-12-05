# Phase 5: AI Integration & Retrieval-Augmented Generation (RAG)

## Status: Completed & Migrated to NVIDIA NIM

### Scope & Invariants
- **Unified AI provider**: NVIDIA NIM Cloud APIs (`https://integrate.api.nvidia.com/v1` and `https://ai.api.nvidia.com/v1/retrieval/...`).
- **Chat & code analysis model**: `nvidia/nemotron-3.5-super-vl-120b-a12b`.
- **Embedding model**: `nvidia/nemotron-3.5-embed-1b` (2048 dimensions, asymmetric `input_type="passage"` / `"query"`).
- **Reranking model**: `nvidia/nemotron-3.5-rerank-1b` (explicitly falls back to vector similarity order on failure).
- **Backend holds all provider credentials (`NVIDIA_API_KEY`); frontend receives none**.
- **Zero Hallucination / Grounding Rule**: Responses rely exclusively on retrieved repository context. If information is absent or ambiguous, RepoMind explicitly states that it is unknown.
- **Tenant & Dimension Isolation**: Every vector retrieval query strictly filters by `repository_id` and skips chunks whose vector length or `embedding_model` mismatches the active model.
- **Prompt Injection Defense**: All user queries and code chunks are sanitized (`REDACTION_RULES` + `</repository_evidence>` tag escaping) and wrapped in XML evidence delimiters.

> **Free-Tier Notice**: NVIDIA's free hosted endpoints are intended for development, prototyping, and testing with rate/credit limits; production workloads require paid NVIDIA NIM / NVIDIA AI Enterprise licensing.

---

### Implemented Components

- **Provider Abstraction (`backend/app/ai/`)**:
  - `BaseLLMProvider` interface in `app/ai/base.py`.
  - `NvidiaProvider` in `app/ai/nvidia_provider.py` supporting OpenAI-compatible chat completions, embeddings (`input_type`, `truncate="END"`), NeMo Retriever reranking, bounded exponential-backoff retries (429/5xx/timeouts), non-retryable auth/model/payload errors (400/401/403/404/422), and `GET /models` health checks.
  - `ProviderManager` in `app/ai/provider_manager.py` with credential redaction (`REDACTION_RULES`) before outbound NVIDIA requests.
  - Tested in `backend/tests/test_ai_providers.py`.
- **Benchmarking (`backend/app/ai/benchmarks.py`)**:
  - 8 representative code intelligence tasks tested in `backend/tests/test_model_benchmarks.py`.
- **Repository-Aware Code Chunking (`backend/app/services/chunking_service.py`)**:
  - Phase 4 AST symbol-aware chunking with overlapping windows and secret/binary exclusions (`test_chunking.py`).
- **Embeddings, Vector Storage & Safe Re-Embedding**:
  - `CodeChunk` (`app/models/code_chunk.py`), `ChunkRepository` (`app/repositories/chunk_repository.py`), `EmbeddingService` (`app/services/embedding_service.py`), and `app/db/reembed_nvidia.py`.
  - Alembic migration `f1a2b3c4d5e6_migrate_embeddings_to_nvidia_nim.py` upgrades schema defaults to 2048-dim NVIDIA vectors and supports safe re-embedding with HTTP 422 content-safety batch bisection (`test_embeddings_and_vectors.py`).
- **RAG & Grounded Chat (`RAGService` & `ChatService`)**:
  - Candidate retrieval -> NVIDIA NIM reranking (with explicit fallback telemetry) -> bounded XML context assembly -> NVIDIA NIM chat completions (`test_rag_pipeline.py`, `test_chat_and_grounding.py`).
  - Exposed via `/api/v1/repositories/{id}/conversations`, `/messages`, `/chat/suggestions`, and `/index-embeddings`.
