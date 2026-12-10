from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

from fastapi import Depends, FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import require_ops_token
from app.api.v1.router import api_v1_router
from app.core.config import Settings, settings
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
    try:
        from app.api.v1.endpoints import chat as chat_ep, health as health_ep

        await chat_ep.chat_service.provider_manager.close()
        await chat_ep.embedding_service.provider_manager.close()
        await health_ep.provider_manager.close()
    except Exception as close_ex:
        logger.warning("Error closing AI provider clients during shutdown: %s", redact_sensitive_text(str(close_ex)))
    await engine.dispose()
    logger.info("Database connections closed.")


CORS_ALLOWED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CORS_ALLOWED_HEADERS = [
    "Authorization",
    "Content-Type",
    "Accept",
    "Origin",
    "X-Requested-With",
    "X-Request-ID",
]
CORS_EXPOSE_HEADERS = ["X-Request-ID", "Retry-After"]


class RootInfoResponse(BaseModel):
    app: str
    tagline: str
    version: str
    status: str
    docs_url: Optional[str] = None
    api_v1_url: str


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str


def create_app(app_settings: Settings = settings) -> FastAPI:
    """Builds and configures the FastAPI application with security middleware."""
    docs_enabled = app_settings.api_docs_enabled
    application = FastAPI(
        title=app_settings.APP_NAME,
        version=app_settings.APP_VERSION,
        description="Backend API for RepoMind — AI-Powered Repository Intelligence Platform.",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )

    # Attach rate limiter
    application.state.limiter = limiter
    application.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # Correlation ID and Request Logging Middleware
    application.add_middleware(RequestCorrelationMiddleware)

    # CORS configuration with explicit methods and headers
    application.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=CORS_ALLOWED_METHODS,
        allow_headers=CORS_ALLOWED_HEADERS,
        expose_headers=CORS_EXPOSE_HEADERS,
    )

    # Trusted Host enforcement (outermost middleware; fail-closed if empty)
    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=app_settings.effective_allowed_hosts,
    )

    # Global Exception Handlers
    register_exception_handlers(application)

    # Include API v1 router
    application.include_router(api_v1_router, prefix="/api/v1")

    @application.get(
        "/",
        response_model=RootInfoResponse,
        summary="Application Information",
        description="Returns metadata about the RepoMind backend application.",
        tags=["General"],
    )
    async def root() -> RootInfoResponse:
        return RootInfoResponse(
            app=app_settings.APP_NAME,
            tagline=app_settings.APP_TAGLINE,
            version=app_settings.APP_VERSION,
            status="running",
            docs_url="/docs" if docs_enabled else None,
            api_v1_url="/api/v1",
        )

    @application.get(
        "/health",
        response_model=HealthResponse,
        summary="Root Health Check",
        description="Confirms that the RepoMind backend service is active.",
        tags=["Health"],
    )
    async def health() -> HealthResponse:
        return HealthResponse(
            status="healthy",
            app=app_settings.APP_NAME,
            version=app_settings.APP_VERSION,
        )

    @application.get(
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
                "inline_fallback_enabled": app_settings.INGESTION_INLINE_FALLBACK,
                "queue": {},
                "error": "Worker queue status unavailable",
            }
        return {
            "status": "healthy",
            "inline_fallback_enabled": app_settings.INGESTION_INLINE_FALLBACK,
            "queue": stats,
        }

    return application


app = create_app()
