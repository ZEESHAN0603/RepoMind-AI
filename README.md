# RepoMind — AI-Powered Repository Intelligence Platform

> "Understand any codebase. Trace every connection. Explain every flow."

RepoMind is a developer-focused SaaS platform for exploring, visualizing, and understanding complex software repositories.

## Architecture & Development Phases

This codebase is structured cleanly by feature and service abstraction across backend and frontend:

- **Phase 1 (Completed)**: Complete frontend application powered by React 19, Tailwind v4, `@xyflow/react`, and typed services.
- **Phase 2 (Completed)**: Backend foundation with FastAPI, Supabase-managed PostgreSQL, JWT authentication, and Argon2 password hashing.
- **Phase 3 (Completed)**: Repository ingestion engine (ZIP upload, GitHub sync, manifest parsing, language percentage calculation).
- **Phase 4 (Completed)**: Multi-language code intelligence (AST & Tree-sitter parsers, symbols, imports, API endpoints).
- **Phase 5 (Completed)**: AI & Grounded RAG integration powered by unified **NVIDIA NIM** (`nvidia/nemotron-3.5-super-vl-120b-a12b` chat, `nvidia/nemotron-3.5-embed-1b` 2048-dim embeddings, `nvidia/nemotron-3.5-rerank-1b` reranking).
- **Phase 6 (Completed)**: Architecture Intelligence (Multi-language module resolver, layer classifier, 6-view graph builder, `@xyflow/react` integration).
- **Phase 7 (Completed)**: Execution Flow Tracing (AST call extraction, multi-tier call resolution, entry-point detection, interactive call graphs, AI flow explanation).
- **Phase 8 (Completed)**: Dependency Analysis & Circular Cycle Detection (Tarjan's algorithm, module import graphs, package manifests).
- **Phase 9 (Completed)**: Repository Update Intelligence (AST Diffing, Line-Shift Invariance, Blast Radius Analysis, Grounded AI Summaries).
- **Phase 10 (Completed)**: Automatic Documentation Generation (7 technical document sections, version history, approval workflows, Monaco/Textarea split editing, Mermaid diagrams, Markdown/HTML/ZIP exports).
- **Phase 11 (Completed)**: Integration & Comprehensive Testing (System Audit, Schema Harmonization, Vite Proxy & Explorer Sync, Cross-Phase End-to-End Pipeline Testing, Update & Doc Consistency, Rate Limiting & Security Hardening, Vercel & Render Deployment Configurations).

## Tech Stack

- **Frontend (Vercel)**: React 19, TypeScript, Vite, Tailwind CSS v4, shadcn/ui, Lucide React, Zustand, TanStack Query, `@xyflow/react`, `@monaco-editor/react`, `react-markdown`, `mermaid`, `cytoscape`
- **Backend (Render)**: FastAPI, SQLAlchemy 2.0 Async, Alembic, `asyncpg`, `slowapi`, Tree-sitter, AST Diffing
- **Database**: Supabase PostgreSQL
- **AI Infrastructure**: NVIDIA NIM APIs (`nvidia/nemotron-3.5-super-vl-120b-a12b`, `nvidia/nemotron-3.5-embed-1b`, `nvidia/nemotron-3.5-rerank-1b`)

## Features
- **Phase 1–4**: Ingestion, AST Parsing, Symbol Extraction, File Tree.
- **Phase 5**: Vector Embeddings (`nvidia/nemotron-3.5-embed-1b`, 2048 dims), NVIDIA Reranking (`nvidia/nemotron-3.5-rerank-1b`), Grounded RAG Search, Chat Assistant.
- **Phase 6**: Multi-View Interactive Architecture Intelligence.
- **Phase 7**: Execution Flow Tracing & Static Call Resolution.
- **Phase 8**: Multi-Module Dependency Analysis & Circular Cycle Detection.
- **Phase 9**: Repository Update Intelligence (AST Diffing, Line-Shift Invariance, Blast Radius Analysis, Grounded AI Summaries).
- **Phase 10**: Automatic Documentation Generation (README, Architecture, API, Execution Flows, Dependencies, Code Reference, Changelogs, Multi-Format Exports).
- **Phase 11**: End-to-End System Integration, Security Hardening (`slowapi`, safe Zip/path traversal, secret sanitization), and Cloud Deployment (Vercel & Render).

## NVIDIA NIM AI Architecture & Setup

RepoMind uses **NVIDIA NIM** as its unified AI provider for chat, code analysis, embeddings, and reranking:

| Capability | Model ID | Endpoint | Notes |
| :--- | :--- | :--- | :--- |
| Chat & Code Analysis | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `POST https://integrate.api.nvidia.com/v1/chat/completions` | OpenAI-compatible non-streaming completions |
| Embeddings | `nvidia/nemotron-3.5-embed-1b` | `POST https://integrate.api.nvidia.com/v1/embeddings` | 2048-dim vectors; uses `input_type="passage"` (indexing) and `"query"` (search), `truncate="END"` |
| Reranking | `nvidia/nemotron-3.5-rerank-1b` | `POST https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-rerank-1b/reranking` | Falls back explicitly to vector-only ranking on API error |

### Required Backend Environment Variables

Copy `backend/.env.example` to `backend/.env` and configure:

- `DATABASE_URL` — Supabase PostgreSQL connection string (`postgresql+asyncpg://...`)
- `JWT_SECRET` — Strong secret (>= 32 characters)
- `NVIDIA_API_KEY` — NVIDIA API key (`nvapi-...`), kept strictly in backend env vars (never exposed to Vercel/browser)
- `NVIDIA_BASE_URL=https://integrate.api.nvidia.com/v1`
- `NVIDIA_CHAT_MODEL=nvidia/nemotron-3.5-super-vl-120b-a12b`
- `NVIDIA_EMBEDDING_MODEL=nvidia/nemotron-3.5-embed-1b`
- `NVIDIA_RERANK_MODEL=nvidia/nemotron-3.5-rerank-1b`
- `NVIDIA_EMBEDDING_DIMENSION=2048`
- `GITHUB_APP_ID` — GitHub App ID (backend only)
- `GITHUB_APP_SLUG` — GitHub App URL slug (e.g. `repomind-ai`)
- `GITHUB_PRIVATE_KEY` — GitHub App PEM private key (backend only, `\n`-escaped or multiline)
- `GITHUB_WEBHOOK_SECRET` — Optional GitHub App webhook HMAC SHA-256 secret

### GitHub App Configuration

1. In GitHub Developer Settings → **GitHub Apps**, configure:
   - **Setup URL** (or **Callback URL**): `<FRONTEND_URL>/settings` (e.g. `http://localhost:5173/settings` in local dev, or `https://your-domain/settings` in production). Backend `/api/v1/auth/github/callback` also redirects browser callbacks to `<FRONTEND_URL>/settings`.
   - **Repository Permissions**: `Contents: Read-only`, `Metadata: Read-only`.
   - **Webhook URL** (optional): `<BACKEND_URL>/api/v1/auth/github/webhook` with `installation` and `installation_repositories` events.
2. Generate a private key (`.pem`) and set `GITHUB_APP_ID`, `GITHUB_APP_SLUG`, `GITHUB_PRIVATE_KEY`, and `GITHUB_WEBHOOK_SECRET` in `backend/.env`.
3. Never expose `GITHUB_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET`, or installation tokens in `VITE_*` frontend variables.

> **Hosted Free-Tier & Production Notice**: NVIDIA's free hosted endpoints (`integrate.api.nvidia.com` / `ai.api.nvidia.com`) are intended for development, prototyping, and testing, and impose rate and credit limits. They do not guarantee production SLAs or unlimited throughput. Production deployments should plan for paid NVIDIA NIM / NVIDIA AI Enterprise licensing or dedicated endpoints.

## Local Development (Windows PowerShell)

### 1. Backend Setup (FastAPI)

```powershell
cd "D:\RepoMind AI\backend"

# Create and activate virtual environment (if not already present)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install dependencies and copy environment template
pip install -r requirements.txt
Copy-Item .env.example .env

# Apply Alembic database migrations
.\.venv\Scripts\python.exe -m alembic upgrade head

# Start the FastAPI server
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 2. Frontend Setup (React + Vite)

```powershell
cd "D:\RepoMind AI"
npm install
npm run dev
```

## Database Migration & Re-Embedding

Upgrading existing repositories to 2048-dimensional NVIDIA embeddings (`nvidia/nemotron-3.5-embed-1b`):

```powershell
cd "D:\RepoMind AI\backend"
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.db.reembed_nvidia --dry-run
.\.venv\Scripts\python.exe -m app.db.reembed_nvidia
```

- `ChunkRepository.search_similar_chunks` excludes any vectors whose dimension or `embedding_model` mismatches the active model so legacy vectors are never mixed with NVIDIA vectors.
- `EmbeddingService` stages all new NVIDIA embeddings before updating rows and bisects batches on HTTP 422 content-safety rejections so valid chunks still succeed.

## Deployment (Vercel + Render + Supabase)

- **Frontend**: Deployed on Vercel (`https://repomind-ai-beta.vercel.app`), configured via `vercel.json` and `.env.example` (`VITE_API_BASE_URL`).
- **Backend**: Deployed on Render (`https://repomind-ai-9o64.onrender.com`), configured via `render.yaml` (`pip install -r requirements.txt && alembic upgrade head`, health check `/api/v1/health`). Set `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `NVIDIA_API_KEY` in the Render dashboard.
- **Database**: Managed Supabase PostgreSQL.

## Testing & Verification (Windows PowerShell)

```powershell
# Frontend Verification
npm run lint
npm run build

# Backend Test Suite (144 Unit & Integration Tests)
backend\.venv\Scripts\python.exe -m pytest "backend/tests" -v

# Cross-Phase End-to-End Integration Test
backend\.venv\Scripts\python.exe -m pytest "backend/tests/test_phase11_cross_phase_integration.py" -v

# Update & Documentation Integration Test
backend\.venv\Scripts\python.exe -m pytest "backend/tests/test_phase11_update_and_documentation_integration.py" -v

# Security Hardening & Rate Limiting Test
backend\.venv\Scripts\python.exe -m pytest "backend/tests/test_phase11_security_hardening.py" -v
```
