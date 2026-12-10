import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, settings
from app.core.logging import RedactingStructuredFormatter, redact_sensitive_text
from app.main import CORS_ALLOWED_HEADERS, CORS_ALLOWED_METHODS, create_app
from app.services.rate_limit_service import DistributedRateLimiter


def _prod_settings(**overrides) -> Settings:
    defaults = {
        "APP_ENV": "production",
        "DEBUG": False,
        "JWT_SECRET": "prod-dummy-jwt-secret-key-at-least-32-chars-01",
        "GITHUB_TOKEN_ENCRYPTION_KEY": "prod-dummy-enc-key-at-least-32-chars-02",
        "OPS_HEALTH_TOKEN": "prod-dummy-ops-token-at-least-32-chars-03",
        "ALLOWED_HOSTS": ["api.repomind.test", "test"],
        "ALLOWED_ORIGINS": ["https://app.repomind.test"],
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_production_disables_api_docs_and_keeps_routes_working():
    """Production (APP_ENV=production, DEBUG=false) disables /docs, /redoc, and /openapi.json."""
    prod_app = create_app(_prod_settings())
    async with AsyncClient(
        transport=ASGITransport(app=prod_app),
        base_url="http://api.repomind.test",
    ) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            res = await client.get(path)
            assert res.status_code == 404, f"Expected 404 for {path} in production"

        root_res = await client.get("/")
        assert root_res.status_code == 200
        assert root_res.json()["docs_url"] is None

        health_res = await client.get("/health")
        assert health_res.status_code == 200
        assert health_res.json()["status"] == "healthy"


@pytest.mark.asyncio
async def test_development_keeps_api_docs_available():
    """Development/testing keeps /docs, /redoc, and /openapi.json enabled."""
    dev_app = create_app(Settings(APP_ENV="development", DEBUG=True))
    async with AsyncClient(
        transport=ASGITransport(app=dev_app),
        base_url="http://localhost",
    ) as client:
        docs_res = await client.get("/docs")
        redoc_res = await client.get("/redoc")
        openapi_res = await client.get("/openapi.json")
        assert docs_res.status_code == 200
        assert redoc_res.status_code == 200
        assert openapi_res.status_code == 200
        assert "paths" in openapi_res.json()


@pytest.mark.asyncio
async def test_trusted_host_accepts_allowed_and_rejects_unexpected():
    """TrustedHostMiddleware accepts configured hosts and rejects unexpected Host headers."""
    prod_app = create_app(_prod_settings(ALLOWED_HOSTS=["api.repomind.test"]))
    async with AsyncClient(
        transport=ASGITransport(app=prod_app),
        base_url="http://api.repomind.test",
    ) as client:
        ok_res = await client.get("/health", headers={"Host": "api.repomind.test"})
        assert ok_res.status_code == 200

        bad_res = await client.get("/health", headers={"Host": "evil.attacker.example"})
        assert bad_res.status_code == 400


@pytest.mark.asyncio
async def test_cors_allows_configured_origin_methods_headers_and_rejects_untrusted():
    """CORS allows configured origins and explicit methods/headers, and rejects untrusted origins."""
    prod_app = create_app(
        _prod_settings(
            ALLOWED_HOSTS=["api.repomind.test"],
            ALLOWED_ORIGINS=["https://app.repomind.test"],
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=prod_app),
        base_url="http://api.repomind.test",
    ) as client:
        preflight_ok = await client.options(
            "/health",
            headers={
                "Origin": "https://app.repomind.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type, X-Request-ID",
            },
        )
        assert preflight_ok.status_code == 200
        assert preflight_ok.headers.get("access-control-allow-origin") == "https://app.repomind.test"
        allowed_methods = preflight_ok.headers.get("access-control-allow-methods", "")
        for method in CORS_ALLOWED_METHODS:
            assert method in allowed_methods
        allowed_headers = preflight_ok.headers.get("access-control-allow-headers", "").lower()
        for header in CORS_ALLOWED_HEADERS:
            assert header.lower() in allowed_headers

        preflight_bad = await client.options(
            "/health",
            headers={
                "Origin": "https://evil.attacker.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight_bad.status_code == 400
        assert "access-control-allow-origin" not in preflight_bad.headers

        req_bad = await client.get(
            "/health",
            headers={"Origin": "https://evil.attacker.example"},
        )
        assert "access-control-allow-origin" not in req_bad.headers


def test_trusted_proxy_and_spoofed_forwarded_for_extraction(monkeypatch: pytest.MonkeyPatch):
    """Only configured TRUSTED_PROXY_IPS can supply X-Forwarded-For; untrusted peers are ignored."""
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", [])
    untrusted_req = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.50"),
        headers={"X-Forwarded-For": "203.0.113.9"},
        state=SimpleNamespace(),
    )
    assert DistributedRateLimiter.extract_client_ip(untrusted_req) == "198.51.100.50"  # type: ignore[arg-type]

    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", ["10.0.0.0/8"])
    trusted_req = SimpleNamespace(
        client=SimpleNamespace(host="10.2.3.4"),
        headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.77, 10.2.3.5"},
        state=SimpleNamespace(),
    )
    assert DistributedRateLimiter.extract_client_ip(trusted_req) == "203.0.113.77"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_spoofed_forwarded_for_cannot_bypass_rate_limit(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Spoofing X-Forwarded-For from an untrusted peer cannot bypass endpoint rate limits."""
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_PER_WINDOW", 1)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", [])

    r1 = await client.post(
        "/api/v1/auth/login",
        json={"email": "nonexistent@repomind.ai", "password": "WrongPassword1!"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert r1.status_code == 401

    r2 = await client.post(
        "/api/v1/auth/login",
        json={"email": "nonexistent@repomind.ai", "password": "WrongPassword1!"},
        headers={"X-Forwarded-For": "203.0.113.11"},
    )
    assert r2.status_code == 429


def test_logging_redacts_pem_blocks_and_ops_tokens(monkeypatch: pytest.MonkeyPatch):
    """Multiline PEM private keys, OPS_HEALTH_TOKEN, and B8 secret patterns are all redacted."""
    dummy_ops = "dummy-ops-health-token-9876543210abcdef"
    monkeypatch.setattr(settings, "OPS_HEALTH_TOKEN", dummy_ops)

    pem_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAtDummyKeyMaterialLine1\n"
        "DummyKeyMaterialLine2+MoreSecretData==\n"
        "-----END RSA PRIVATE KEY-----"
    )
    truncated_pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw"

    formatter = RedactingStructuredFormatter(use_json=True, service_name="repomind-sec-test")
    record = logging.LogRecord(
        name="repomind.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=(
            "Failure with key=%s ops_health_token=%s raw=%s "
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.dummySignatureVal "
            "gh=ghp_DummyGitHubToken123456 nv=nvapi-DummyNvidiaKey123456 "
            "db=postgresql+asyncpg://pguser:DummyDbPass99@db.example.com:5432/app "
            "b2_application_key=DummyB2AppKeySecret"
        ),
        args=(pem_block, "dummy-inline-ops-secret-123456", dummy_ops),
        exc_info=None,
    )
    record.error = truncated_pem

    formatted = formatter.format(record)
    parsed = json.loads(formatted)

    for forbidden in (
        "MIIEowIBAAKCAQEAtDummyKeyMaterialLine1",
        "DummyKeyMaterialLine2",
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw",
        dummy_ops,
        "dummy-inline-ops-secret-123456",
        "dummySignatureVal",
        "ghp_DummyGitHubToken123456",
        "nvapi-DummyNvidiaKey123456",
        "DummyDbPass99",
        "DummyB2AppKeySecret",
    ):
        assert forbidden not in formatted
        assert forbidden not in parsed["message"]
        assert forbidden not in parsed["error"]

    assert "[REDACTED_PRIVATE_KEY]" in parsed["message"]
    assert "[REDACTED_PRIVATE_KEY]" in parsed["error"]
    assert "Authorization: Bearer [REDACTED]" == redact_sensitive_text(
        "Authorization: Bearer dummy-bearer-token-123456"
    )


def test_no_unused_privileged_credentials_in_code_or_templates():
    """Removed unused credentials (SUPABASE_SERVICE_ROLE_KEY, GEMINI_API_KEY) are absent from app & deploy templates."""
    assert not hasattr(settings, "SUPABASE_SERVICE_ROLE_KEY")
    assert not hasattr(settings, "GEMINI_API_KEY")

    repo_root = Path(__file__).resolve().parents[2]
    render_yaml = (repo_root / "render.yaml").read_text(encoding="utf-8")
    backend_env_example = (repo_root / "backend" / ".env.example").read_text(encoding="utf-8")

    for forbidden in ("SUPABASE_SERVICE_ROLE_KEY", "GEMINI_API_KEY"):
        assert forbidden not in render_yaml
        assert forbidden not in backend_env_example
