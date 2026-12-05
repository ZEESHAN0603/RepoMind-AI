from typing import Dict, List, Optional
from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app.ai.provider_manager import ProviderManager
from app.core.config import settings
from app.db.session import check_db_health

router = APIRouter()
provider_manager = ProviderManager()


class HealthCheckResponse(BaseModel):
    status: str
    app: str
    version: str
    environment: str
    database: str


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
        environment=settings.APP_ENV,
        database="connected" if db_ok else "disconnected",
    )


@router.get(
    "/health/ai-providers",
    response_model=AIProvidersHealthResponse,
    summary="AI Providers Health Check",
    description="Inspect NVIDIA NIM configuration, connectivity, latency, and model catalog availability without calling inference endpoints or exposing credentials.",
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
