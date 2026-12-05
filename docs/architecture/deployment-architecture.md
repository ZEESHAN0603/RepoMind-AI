# Deployment Architecture

## 1. Global Infrastructure Topology

```text
┌─────────────────────────┐
│     Vercel (Frontend)   │
│  React 19 + Vite + SPA  │
│  repomind-ai-beta...    │
└────────────┬────────────┘
             │ HTTPS (JWT Auth)
             ▼
┌─────────────────────────┐
│   Render (FastAPI API)  │
│ Python 3.11 + SQLAlchemy│
│ repomind-ai-9o64...     │
└──────┬────────────┬─────┘
       │            │
       │ (HTTPS)    │ (HTTPS + Bearer NVIDIA_API_KEY)
       ▼            ▼
┌──────────────┐  ┌───────────────────────────────────────────────┐
│   Supabase   │  │              NVIDIA NIM Cloud APIs            │
│  PostgreSQL  │  │  - integrate.api.nvidia.com/v1 (Chat/Embed)   │
└──────────────┘  │  - ai.api.nvidia.com/v1/retrieval/.../reranking│
                  └───────────────────────────────────────────────┘
```

## 2. Component Hosting Breakdown

| Component | Target Platform | Environment / Specifications | Communication Security |
| :--- | :--- | :--- | :--- |
| **Frontend UI** | Vercel | Vite React SPA (`https://repomind-ai-beta.vercel.app`) | TLS 1.3, zero AI secrets exposed |
| **Backend API** | Render | Web Service (`https://repomind-ai-9o64.onrender.com`, Python 3.11, Uvicorn) | TLS 1.3, holds `JWT_SECRET` and `NVIDIA_API_KEY` |
| **AI Provider** | NVIDIA NIM | Hosted APIs (`nvidia/nemotron-3.5-super-vl-120b-a12b`, `nvidia/nemotron-3.5-embed-1b`, `nvidia/nemotron-3.5-rerank-1b`) | HTTPS with backend-only `Authorization: Bearer <NVIDIA_API_KEY>` |
| **Relational Database** | Supabase | Managed PostgreSQL 15+ (Direct/Session 5432 or Pooler 6543) | TLS 1.3, SSL pooling, statement cache disabled on `:6543` |

## 3. Render Environment Variables

Configure the following in Render (`render.yaml` + dashboard secrets):
- `NVIDIA_API_KEY` (secret, `sync: false`)
- `NVIDIA_BASE_URL=https://integrate.api.nvidia.com/v1`
- `NVIDIA_CHAT_MODEL=nvidia/nemotron-3.5-super-vl-120b-a12b`
- `NVIDIA_EMBEDDING_MODEL=nvidia/nemotron-3.5-embed-1b`
- `NVIDIA_RERANK_MODEL=nvidia/nemotron-3.5-rerank-1b`
- `NVIDIA_EMBEDDING_DIMENSION=2048`
- `NVIDIA_RERANK_ENABLED=true`
- `ALLOWED_ORIGINS=["https://repomind-ai-beta.vercel.app","https://repomind.vercel.app","http://localhost:5173","http://localhost:3000"]`

> **Production Considerations**: Hosted free-tier NVIDIA NIM endpoints are rate-limited and intended for development, prototyping, and testing. Provision paid NVIDIA AI Enterprise / dedicated NIM endpoints for production SLAs.
