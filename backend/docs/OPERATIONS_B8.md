# RepoMind — B8 Operations, Monitoring & Recovery Guide

## 1. Local vs. Render Deployment Configuration

### Web Service (API)
- Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- Health check path (Render): `/api/v1/health/live` (liveness) or `/api/v1/health/ready` (readiness).
- Environment:
  - `APP_ENV=production`
  - `JWT_SECRET=<independent-32+-char-secret>`
  - `GITHUB_TOKEN_ENCRYPTION_KEY=<independent-32+-char-secret>`
  - `LOG_FORMAT=json`, `LOG_SERVICE_NAME=repomind-api`

### Background Worker Service (Dedicated Render Worker)
- Start command: `python -m app.worker`
- Set `INGESTION_INLINE_FALLBACK=false` on the web service when running a dedicated worker so ingestion executes durably in the worker process.
- Coordinated settings across **both** web service and worker:
  - `DATABASE_URL` (same Supabase PostgreSQL instance)
  - `B2_ENDPOINT_URL`, `B2_REGION`, `B2_BUCKET_NAME`, `B2_KEY_ID`, `B2_APPLICATION_KEY`, `B2_KEY_PREFIX`
  - `GITHUB_APP_ID`, `GITHUB_APP_SLUG`, `GITHUB_PRIVATE_KEY` (or base64/path), `GITHUB_TOKEN_ENCRYPTION_KEY`
  - `INGESTION_STALE_JOB_TIMEOUT_SECONDS`, `WORKER_HEARTBEAT_STALE_SECONDS`
  - `CLEANUP_SWEEP_ENABLED=false` (keep disabled until staging verification is complete)

## 2. Health & Monitoring Endpoints

- `GET /api/v1/health/live` — Process liveness (`200`), independent of DB and B2.
- `GET /api/v1/health/ready` — Readiness (`200` / `503`), verifies DB and configured B2 connectivity.
- `GET /api/v1/health/db` — Database connectivity + Alembic `alembic_version` revision (read-only; never runs migrations).
- `GET /api/v1/health/storage` — Non-destructive B2 `ListObjectsV2 (max-keys=1)` check without exposing credentials.
- `GET /api/v1/health/worker` — Active worker heartbeats, queue counts, stale jobs, cleanup backlog, and `last_success_at`.

## 3. Operational Procedures

### Stale Ingestion Jobs
1. Check `GET /api/v1/health/worker` for `stale_jobs > 0` or `active_workers == 0`.
2. Verify the Render worker service is running (`python -m app.worker`).
3. On worker startup/loop, `recover_stale_jobs()` automatically transitions jobs with expired `heartbeat_at` back to `retry_wait` (or `failed` if `retry_count >= max_retries`) without disturbing completed jobs.

### Failed StorageCleanupTask Records
1. Inspect `cleanup_tasks` counts in `GET /api/v1/health/worker`.
2. Before enabling `CLEANUP_SWEEP_ENABLED=true`, verify B2 connectivity via `GET /api/v1/health/storage`.
3. `StorageCleanupService.sweep_pending_tasks()` retries `pending`/`failed` tasks with exponential backoff, skips any `object_key` still referenced in `repository_snapshots`, marks tasks `permanently_failed` after `max_retries`, and adjusts `UserUsageSummary` only after confirmed B2 deletion.

### Database Unavailability
- `/api/v1/health/live` continues returning `200`; `/api/v1/health/ready` and `/api/v1/health/db` return `503`.
- Distributed rate limiting fails **closed** (`503`) on auth endpoints (`/auth/login`, `/auth/register`, `/auth/refresh`) and fails **open** (logged warning) on non-auth endpoints when `RATE_LIMIT_FAIL_OPEN_DEFAULT=true`.

### Backblaze B2 Connectivity Problems
- `/api/v1/health/storage` and `/api/v1/health/ready` return `503` with sanitized error messages (credentials redacted).
- Verify `B2_ENDPOINT_URL`, `B2_BUCKET_NAME`, `B2_KEY_ID`, and `B2_APPLICATION_KEY` in the Render dashboard.
