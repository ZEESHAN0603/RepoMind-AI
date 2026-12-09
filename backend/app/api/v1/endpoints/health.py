from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.provider_manager import ProviderManager
from app.api.v1.dependencies import require_ops_token
from app.core.config import settings
from app.core.logging import logger, redact_sensitive_text
from app.db.session import check_db_health, get_db
from app.models.ingestion_job import IN_FLIGHT_JOB_STATUSES, RepositoryIngestionJob
from app.models.operational_state import WorkerHeartbeat
from app.models.usage_tracking import StorageCleanupTask
from app.services.rate_limit_service import rate_limit_dependency
from app.services.storage_service import ObjectStorageService

router = APIRouter()
provider_manager = ProviderManager()


class LivenessResponse(BaseModel):
    status: str
    app: str
    version: str


class HealthCheckResponse(BaseModel):
    status: str
    app: str
    version: str
    database: str


class ReadinessResponse(BaseModel):
    status: str
    app: str
    version: str
    database: str
    storage: str


class DatabaseHealthResponse(BaseModel):
    status: str
    connected: bool
    migration_revision: Optional[str] = None
    error: Optional[str] = None


class StorageHealthResponse(BaseModel):
    status: str
    configured: bool
    reachable: bool
    error: Optional[str] = None


class WorkerHealthResponse(BaseModel):
    status: str
    active_workers: int
    workers: List[Dict[str, Any]] = []
    queue: Dict[str, int] = {}
    stale_jobs: int = 0
    cleanup_tasks: Dict[str, int] = {}
    last_success_at: Optional[str] = None


class ProviderStatusItem(BaseModel):
    provider: str
    status: str
    is_available: bool
    has_generation_model: bool = False
    has_embedding_model: bool = False
    has_rerank_model: bool = False
    latency_ms: float
    error_message: Optional[str] = None
    available_models: List[str] = []


class AIProvidersHealthResponse(BaseModel):
    primary_provider: str
    chat_model: str
    embedding_model: str
    rerank_model: str
    providers: Dict[str, ProviderStatusItem]


@router.get(
    "/health",
    response_model=HealthCheckResponse,
    summary="API v1 Health Check",
    description="Check the operational status of the RepoMind v1 API and database.",
)
async def api_v1_health(response: Response) -> HealthCheckResponse:
    db_ok = await check_db_health()
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthCheckResponse(
        status="healthy" if db_ok else "degraded",
        app=settings.APP_NAME,
        version=settings.APP_VERSION,
        database="connected" if db_ok else "disconnected",
    )


@router.get(
    "/health/live",
    response_model=LivenessResponse,
    summary="Liveness Probe",
    description="Process liveness check independent of external database or storage dependencies.",
)
async def liveness_probe() -> LivenessResponse:
    return LivenessResponse(
        status="alive",
        app=settings.APP_NAME,
        version=settings.APP_VERSION,
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness Probe",
    description="Verifies that required dependencies (database and configured object storage) are ready.",
)
async def readiness_probe(response: Response) -> ReadinessResponse:
    db_ok = await check_db_health()
    storage_svc = ObjectStorageService()
    storage_info = await storage_svc.check_health()
    storage_ok = (not storage_info["configured"]) or storage_info["reachable"]

    ready = db_ok and storage_ok
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if ready else "not_ready",
        app=settings.APP_NAME,
        version=settings.APP_VERSION,
        database="connected" if db_ok else "disconnected",
        storage="ready" if storage_ok else "not_ready",
    )


@router.get(
    "/health/db",
    response_model=DatabaseHealthResponse,
    summary="Database Health Check",
    description="Checks database connectivity and current Alembic migration revision without running migrations.",
    dependencies=[Depends(require_ops_token)],
)
async def database_health(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> DatabaseHealthResponse:
    try:
        ping = await db.execute(text("SELECT 1"))
        connected = ping.scalar() == 1
    except Exception as exc:
        logger.warning("Database health endpoint failed: %s", redact_sensitive_text(str(exc)))
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return DatabaseHealthResponse(
            status="disconnected",
            connected=False,
            migration_revision=None,
            error="Database connection unavailable",
        )

    revision: Optional[str] = None
    try:
        rev_res = await db.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
        revision = rev_res.scalar_one_or_none()
    except Exception:
        revision = None

    if not connected:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return DatabaseHealthResponse(
            status="disconnected",
            connected=False,
            migration_revision=revision,
            error="Database ping failed",
        )

    return DatabaseHealthResponse(
        status="healthy",
        connected=True,
        migration_revision=revision,
        error=None,
    )


@router.get(
    "/health/storage",
    response_model=StorageHealthResponse,
    summary="Object Storage Health Check",
    description="Checks Backblaze B2 configuration and safe read-only connectivity without exposing secrets.",
    dependencies=[Depends(require_ops_token)],
)
async def storage_health(response: Response) -> StorageHealthResponse:
    storage_svc = ObjectStorageService()
    info = await storage_svc.check_health()
    if info["configured"] and not info["reachable"]:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return StorageHealthResponse(
        status=info["status"],
        configured=info["configured"],
        reachable=info["reachable"],
        error=info["error"],
    )


@router.get(
    "/health/worker",
    response_model=WorkerHealthResponse,
    summary="Worker & Queue Health Check",
    description="Reports worker heartbeats, queue counts, stale jobs, cleanup backlog, and last successful job time.",
    dependencies=[Depends(require_ops_token)],
)
async def worker_health(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> WorkerHealthResponse:
    now = datetime.now(timezone.utc)
    stale_worker_cutoff = now - timedelta(seconds=settings.WORKER_HEARTBEAT_STALE_SECONDS)
    stale_job_cutoff = now - timedelta(seconds=settings.INGESTION_STALE_JOB_TIMEOUT_SECONDS)

    try:
        workers_rows = (
            await db.execute(
                select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_heartbeat_at.desc())
            )
        ).scalars().all()

        active_workers = 0
        last_success: Optional[datetime] = None
        worker_items: List[Dict[str, Any]] = []
        for w in workers_rows:
            hb = w.last_heartbeat_at
            if hb is not None and hb.tzinfo is None:
                hb = hb.replace(tzinfo=timezone.utc)
            is_alive = w.status == "running" and hb is not None and hb >= stale_worker_cutoff
            if is_alive:
                active_workers += 1
            if w.last_success_at is not None:
                ls = w.last_success_at if w.last_success_at.tzinfo else w.last_success_at.replace(tzinfo=timezone.utc)
                if last_success is None or ls > last_success:
                    last_success = ls
            worker_items.append(
                {
                    "worker_id": w.worker_id,
                    "status": w.status,
                    "alive": is_alive,
                    "active_job_id": w.active_job_id,
                    "processed_count": w.processed_count,
                    "failed_count": w.failed_count,
                    "last_heartbeat_at": hb.isoformat() if hb else None,
                    "last_success_at": w.last_success_at.isoformat() if w.last_success_at else None,
                }
            )

        # Queue counts by status
        queue_rows = (
            await db.execute(
                select(RepositoryIngestionJob.status, func.count(RepositoryIngestionJob.id)).group_by(
                    RepositoryIngestionJob.status
                )
            )
        ).all()
        queue_counts = {str(st): int(cnt) for st, cnt in queue_rows}

        stale_jobs = (
            await db.execute(
                select(func.count(RepositoryIngestionJob.id)).where(
                    RepositoryIngestionJob.status.in_(IN_FLIGHT_JOB_STATUSES),
                    RepositoryIngestionJob.heartbeat_at < stale_job_cutoff,
                )
            )
        ).scalar() or 0

        cleanup_rows = (
            await db.execute(
                select(StorageCleanupTask.status, func.count(StorageCleanupTask.id)).group_by(
                    StorageCleanupTask.status
                )
            )
        ).all()
        cleanup_counts = {str(st): int(cnt) for st, cnt in cleanup_rows}
    except Exception as exc:
        logger.warning("Worker health endpoint failed: %s", redact_sensitive_text(str(exc)))
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return WorkerHealthResponse(
            status="degraded",
            active_workers=0,
            workers=[],
            queue={},
            stale_jobs=0,
            cleanup_tasks={},
            last_success_at=None,
        )

    overall_status = "healthy" if active_workers > 0 or stale_jobs == 0 else "degraded"
    if stale_jobs > 0 and active_workers == 0:
        overall_status = "degraded"

    return WorkerHealthResponse(
        status=overall_status,
        active_workers=active_workers,
        workers=worker_items,
        queue=queue_counts,
        stale_jobs=int(stale_jobs),
        cleanup_tasks=cleanup_counts,
        last_success_at=last_success.isoformat() if last_success else None,
    )


@router.get(
    "/health/ai-providers",
    response_model=AIProvidersHealthResponse,
    summary="AI Providers Health Check",
    description="Inspect NVIDIA NIM configuration, connectivity, latency, and model catalog availability without calling inference endpoints or exposing credentials.",
    dependencies=[
        Depends(require_ops_token),
        Depends(
            rate_limit_dependency(
                scope="ops_ai_providers_health",
                limit_attr="RATE_LIMIT_OPS_PER_WINDOW",
                default_limit=30,
                fail_open=False,
                ip_only=True,
            )
        ),
    ],
)
async def ai_providers_health() -> AIProvidersHealthResponse:
    health_dict = await provider_manager.check_health()
    items = {
        name: ProviderStatusItem(
            provider=h.provider,
            status=h.status.value if hasattr(h.status, "value") else str(h.status),
            is_available=h.is_available,
            has_generation_model=h.has_generation_model,
            has_embedding_model=h.has_embedding_model,
            has_rerank_model=h.has_rerank_model,
            latency_ms=h.latency_ms,
            error_message=h.error_message,
            available_models=h.available_models,
        )
        for name, h in health_dict.items()
    }
    return AIProvidersHealthResponse(
        primary_provider="nvidia",
        chat_model=settings.NVIDIA_CHAT_MODEL,
        embedding_model=settings.NVIDIA_EMBEDDING_MODEL,
        rerank_model=settings.NVIDIA_RERANK_MODEL,
        providers=items,
    )
