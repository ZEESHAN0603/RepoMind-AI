# AI & RAG Architecture (NVIDIA NIM)

## 1. Unified NVIDIA NIM Provider Architecture

RepoMind uses **NVIDIA NIM** as its sole AI provider across chat/code analysis, dense embeddings, and passage reranking:

1. **Chat & Code Analysis**
   - Model: `nvidia/nemotron-3.5-super-vl-120b-a12b`
   - Endpoint: `POST https://integrate.api.nvidia.com/v1/chat/completions`
   - Used for repository Q&A, execution flow explanations, update change summaries, and architecture/code analysis.
2. **Dense Code & Query Embeddings**
   - Model: `nvidia/nemotron-3.5-embed-1b` (2048-dimensional vectors)
   - Endpoint: `POST https://integrate.api.nvidia.com/v1/embeddings`
   - Asymmetric modes: `input_type="passage"` during repository chunk indexing and `input_type="query"` during semantic retrieval, with `truncate="END"`.
3. **Passage Reranking**
   - Model: `nvidia/nemotron-3.5-rerank-1b`
   - Endpoint: `POST https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-rerank-1b/reranking`
   - Request schema: `{"model": ..., "query": {"text": ...}, "passages": [{"text": ...}], "truncate": "END"}`
   - Response schema: `{"rankings": [{"index": int, "logit": float}, ...], "usage": {...}}`
   - If reranking fails or returns empty rankings, `RAGService` logs the failure and falls back transparently to vector-similarity ordering (`reranked=False`, `rerank_fallback_reason` populated).

> **Hosted Free-Tier Disclaimer**: NVIDIA's free hosted endpoints are intended for development, prototyping, and testing and enforce rate/credit limits. Production deployments with strict throughput or SLA needs require paid NVIDIA NIM / NVIDIA AI Enterprise licensing.

## 2. Component Topology

```text
[User / Frontend UI (Vercel)]
       │
       ▼ (JWT Authenticated REST)
[FastAPI Backend (Render)]
       │
       ├─► [ProviderManager] (Secret Redaction & Unified Routing)
       │         │
       │         └─► [NvidiaProvider] (HTTPX Async Client, Bounded Exponential Retries)
       │                   ├─► /v1/chat/completions
       │                   ├─► /v1/embeddings
       │                   └─► ai.api.nvidia.com/v1/retrieval/.../reranking
       │
       ├─► [ChunkingService] (AST Symbol-Aware Chunker)
       ├─► [EmbeddingService] (Batch Indexer & Safe In-Place Re-Embedder)
       ├─► [RAGService] (Vector Candidate Retrieval -> NVIDIA Rerank -> Grounded Context)
       └─► [ChatService / ExecutionExplainerService / AIChangeSummaryService]
                 │
                 └─► CodeChunk (2048-dim) & Chat History in Supabase PostgreSQL
```

## 3. Provider Error Classification & Retry Policy

`NvidiaProvider` maps HTTP and transport anomalies into domain exceptions (`app/ai/exceptions.py`):

- `AUTHENTICATION_ERROR` (HTTP 401/403): Non-retryable (`is_recoverable=False`).
- `MODEL_NOT_FOUND` (HTTP 404): Non-retryable (`is_recoverable=False`).
- `INVALID_RESPONSE` / `ContextLengthExceededError` (HTTP 400/422 or malformed payload/non-finite vector): Non-retryable.
- `RATE_LIMITED` (HTTP 429): Retryable with bounded exponential backoff (`NVIDIA_MAX_RETRIES`), honoring `Retry-After` when bounded.
- `SERVER_ERROR` (HTTP 5xx): Retryable with bounded exponential backoff.
- `TIMEOUT_ERROR` / `CONNECTION_ERROR`: Retryable with bounded exponential backoff.

## 4. Health Check Status Hierarchy

`GET /api/v1/health/ai-providers` queries `GET /v1/models` (without invoking paid/rate-limited inference endpoints) and reports:
- `not_configured`: `NVIDIA_API_KEY` missing.
- `connected`: API reachable, authenticated, and configured models available.
- `authentication_failed`: HTTP 401/403.
- `generation_model_missing` / `embedding_model_missing`: Configured model missing from catalog.
- `server_unavailable` / `request_timed_out` / `invalid_response` / `unknown_failure`.

## 5. Vector Storage, Dimension Integrity & Re-Embedding

- **Schema**: `CodeChunk` (`backend/app/models/code_chunk.py`) stores vectors in `embedding_json`, with `embedding_model` (`nvidia/nemotron-3.5-embed-1b`) and `dimension` (`2048`).
- **Tenant & Dimension Isolation**: `ChunkRepository.search_similar_chunks` filters strictly by `repository_id` and skips any chunk whose vector length or `embedding_model` does not match the active query embedding, preventing legacy 768-dim vectors from ever mixing with 2048-dim NVIDIA vectors.
- **Migration**: Alembic revision `f1a2b3c4d5e6` updates column widths/defaults, adds `ix_code_chunks_repo_model_dim`, and safely backs up/alters any manually added `pgvector` `embedding` column on PostgreSQL to `vector(2048)`. Run `python -m app.db.reembed_nvidia` to re-embed existing chunks in place without losing IDs or metadata.
