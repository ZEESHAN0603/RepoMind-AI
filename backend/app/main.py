from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import Depends, FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import require_ops_token
from app.api.v1.router import api_v1_router
from app.core.config import settings
from app.core.error_handlers import register_exception_handlers
from app.core.limiter import limiter
from app.core.logging import logger, redact_sensitive_text, setup_logging
from app.core.middleware import RequestCorrelationMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
import app.models  # Ensure all models are registered on Base.metadata
from app.db.base import Base
from app.db.session import async_session_maker, check_db_health, engine, get_db


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application startup and shutdown lifecycle management."""
    setup_logging(
        settings.LOG_LEVEL,
        log_format=settings.LOG_FORMAT,
        service_name=settings.LOG_SERVICE_NAME,
    )
    logger.info(f"Starting {settings.APP_NAME} v{settings.APP_VERSION} ({settings.APP_ENV})")

    # Verify or initialize database schema
    try:
        is_production = (settings.APP_ENV or "").strip().lower() == "production"
        if is_production:
            logger.info(
                "Production environment detected: skipping Base.metadata.create_all; relying on Alembic migrations."
            )
        else:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        db_connected = await check_db_health()
        if db_connected:
            logger.info("Database connectivity established successfully.")
            # Recover orphaned/interrupted ingestion jobs from previous server restarts
            try:
                from app.repositories.ingestion_job_repository import IngestionJobRepository

                async with async_session_maker() as session:
                    job_repo = IngestionJobRepository(session)
                    rec_stats = await job_repo.recover_interrupted_jobs(
                        stale_after_seconds=settings.INGESTION_STALE_JOB_TIMEOUT_SECONDS,
                        include_all_in_flight=True,
                    )
                    if rec_stats["requeued"] or rec_stats["failed"]:
                        logger.info(
                            "Recovered interrupted ingestion jobs on startup: requeued=%d, failed=%d",
                            rec_stats["requeued"],
                            rec_stats["failed"],
                        )
            except Exception as cleanup_ex:
                logger.warning("Could not execute orphaned job cleanup during startup: %s", cleanup_ex)
        else:
            logger.warning("Database connectivity check returned false.")
    except Exception as ex:
        logger.error(f"Error initializing database connection during startup: {ex}")

    yield

    logger.info(f"Shutting down {settings.APP_NAME}...")
    await engine.dispose()
    logger.info("Database connections closed.")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Backend API for RepoMind — AI-Powered Repository Intelligence Platform.",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# Attach rate limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Correlation ID and Request Logging Middleware
app.add_middleware(RequestCorrelationMiddleware)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global Exception Handlers
register_exception_handlers(app)

# Include API v1 router
app.include_router(api_v1_router, prefix="/api/v1")


class RootInfoResponse(BaseModel):
    app: str
    tagline: str
    version: str
    status: str
    docs_url: str
    api_v1_url: str


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str


@app.get(
    "/",
    response_model=RootInfoResponse,
    summary="Application Information",
    description="Returns metadata about the RepoMind backend application.",
    tags=["General"],
)
async def root() -> RootInfoResponse:
    return RootInfoResponse(
        app=settings.APP_NAME,
        tagline=settings.APP_TAGLINE,
        version=settings.APP_VERSION,
        status="running",
        docs_url="/docs",
        api_v1_url="/api/v1",
    )


@app.get(
    "/health",
    response_model=HealthResponse,
    summary="Root Health Check",
    description="Confirms that the RepoMind backend service is active.",
    tags=["Health"],
)
async def health() -> HealthResponse:
    return HealthResponse(
        status="healthy",
        app=settings.APP_NAME,
        version=settings.APP_VERSION,
    )


@app.get(
    "/health/worker",
    summary="Durable Ingestion Queue Status",
    description="Returns queue depth and durable ingestion job status counts.",
    tags=["Health"],
    dependencies=[Depends(require_ops_token)],
)
async def worker_queue_health(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.repositories.ingestion_job_repository import IngestionJobRepository

    try:
        stats = await IngestionJobRepository(db).get_queue_stats()
    except Exception as exc:
        logger.warning("Root worker health endpoint failed: %s", redact_sensitive_text(str(exc)))
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "degraded",
            "inline_fallback_enabled": settings.INGESTION_INLINE_FALLBACK,
            "queue": {},
            "error": "Worker queue status unavailable",
        }
    return {
        "status": "healthy",
        "inline_fallback_enabled": settings.INGESTION_INLINE_FALLBACK,
        "queue": stats,
    }
