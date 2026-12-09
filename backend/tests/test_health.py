import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_root_endpoint(client: AsyncClient):
    response = await client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["app"] == "RepoMind"
    assert data["status"] == "running"
    assert "docs_url" in data
    assert "X-Request-ID" in response.headers


@pytest.mark.asyncio
async def test_health_endpoint(client: AsyncClient):
    response = await client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["app"] == "RepoMind"


@pytest.mark.asyncio
async def test_api_v1_health_endpoint(client: AsyncClient):
    response = await client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] in ("healthy", "degraded")
    assert data["app"] == "RepoMind"
    assert "database" in data


@pytest.mark.asyncio
async def test_docs_accessible(client: AsyncClient):
    response = await client.get("/docs")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_correlation_id_propagation(client: AsyncClient):
    custom_id = "test-custom-correlation-id-12345"
    response = await client.get("/health", headers={"X-Request-ID": custom_id})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == custom_id


@pytest.mark.asyncio
async def test_ai_providers_health_endpoint(client: AsyncClient, monkeypatch):
    from app.api.v1.endpoints import health as health_endpoint
    from app.ai.schemas import HealthStatus, ProviderHealth
    from app.core.config import settings

    async def mock_check_health():
        return {
            "nvidia": ProviderHealth(
                provider="nvidia",
                is_available=False,
                status=HealthStatus.NOT_CONFIGURED,
                error_message="NVIDIA_API_KEY is not configured.",
            )
        }

    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", "test-ops-token-32-chars-minimum-123456")
    monkeypatch.setattr(health_endpoint.provider_manager, "check_health", mock_check_health)
    response = await client.get(
        "/api/v1/health/ai-providers",
        headers={"Authorization": "Bearer test-ops-token-32-chars-minimum-123456"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["primary_provider"] == "nvidia"
    assert "nvidia" in data["providers"]
    assert data["providers"]["nvidia"]["status"] == "not_configured"
