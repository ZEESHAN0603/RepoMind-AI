from contextlib import asynccontextmanager
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import DEFAULT_DEV_JWT_SECRET, Settings, settings
from app.core.crypto import _get_fernet_key, decrypt_secret, encrypt_secret


VALID_PROD_JWT = "x9K!mP2qL8vR4tZ7wN3yB6cF1hJ5kM0s"
VALID_PROD_ENC_KEY = Fernet.generate_key().decode()
VALID_PROD_OPS_TOKEN = "p4W@nQ7rT2vX9zB5cM8kL1jH6fD3gS0a"


@pytest.mark.parametrize(
    "bad_jwt",
    [
        "",
        "   ",
        DEFAULT_DEV_JWT_SECRET,
        "replace-this-with-a-secure-random-secret-key-at-least-32-chars-long",
        "changeme",
        "short-secret",
        "a" * 40,
        "my-placeholder-jwt-secret-value-123456",
    ],
)
def test_production_rejects_insecure_jwt_secret(bad_jwt: str):
    """Production must reject empty, default, placeholder, short, or low-entropy JWT secrets."""
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET=bad_jwt,
            GITHUB_TOKEN_ENCRYPTION_KEY=VALID_PROD_ENC_KEY,
            OPS_HEALTH_TOKEN=VALID_PROD_OPS_TOKEN,
        )


@pytest.mark.parametrize(
    "bad_enc_key",
    [
        "",
        "   ",
        "short-key",
        "replace-this-with-an-encryption-key-32chars",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        VALID_PROD_JWT,  # Must not equal JWT_SECRET
    ],
)
def test_production_rejects_missing_or_non_independent_github_encryption_key(bad_enc_key: str):
    """Production must require an independent, non-placeholder GITHUB_TOKEN_ENCRYPTION_KEY."""
    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            JWT_SECRET=VALID_PROD_JWT,
            GITHUB_TOKEN_ENCRYPTION_KEY=bad_enc_key,
            OPS_HEALTH_TOKEN=VALID_PROD_OPS_TOKEN,
        )


def test_production_accepts_valid_independent_secrets():
    """Production accepts strong JWT_SECRET paired with an independent GITHUB_TOKEN_ENCRYPTION_KEY."""
    prod_settings = Settings(
        APP_ENV="production",
        JWT_SECRET=VALID_PROD_JWT,
        GITHUB_TOKEN_ENCRYPTION_KEY=VALID_PROD_ENC_KEY,
        OPS_HEALTH_TOKEN=VALID_PROD_OPS_TOKEN,
    )
    assert prod_settings.APP_ENV == "production"
    assert prod_settings.JWT_SECRET == VALID_PROD_JWT
    assert prod_settings.GITHUB_TOKEN_ENCRYPTION_KEY == VALID_PROD_ENC_KEY


def test_development_preserves_default_jwt_and_derived_encryption(monkeypatch):
    """Local development preserves default JWT_SECRET and JWT-derived encryption when key is unset."""
    dev_settings = Settings(
        APP_ENV="development",
        JWT_SECRET=DEFAULT_DEV_JWT_SECRET,
        GITHUB_TOKEN_ENCRYPTION_KEY="",
    )
    assert dev_settings.APP_ENV == "development"

    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "JWT_SECRET", DEFAULT_DEV_JWT_SECRET)
    monkeypatch.setattr(settings, "GITHUB_TOKEN_ENCRYPTION_KEY", "")

    cipher = encrypt_secret("ghp_dev_token_123")
    assert cipher
    assert decrypt_secret(cipher) == "ghp_dev_token_123"


def test_crypto_runtime_blocks_jwt_derivation_in_production(monkeypatch):
    """Runtime crypto helper refuses to derive from JWT_SECRET or reuse JWT_SECRET in production."""
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "JWT_SECRET", VALID_PROD_JWT)

    monkeypatch.setattr(settings, "GITHUB_TOKEN_ENCRYPTION_KEY", "")
    with pytest.raises(RuntimeError):
        _get_fernet_key()

    monkeypatch.setattr(settings, "GITHUB_TOKEN_ENCRYPTION_KEY", VALID_PROD_JWT)
    with pytest.raises(RuntimeError):
        _get_fernet_key()

    monkeypatch.setattr(settings, "GITHUB_TOKEN_ENCRYPTION_KEY", VALID_PROD_ENC_KEY)
    cipher = encrypt_secret("ghp_prod_token_456")
    assert decrypt_secret(cipher) == "ghp_prod_token_456"


@pytest.mark.asyncio
async def test_lifespan_skips_create_all_in_production_and_runs_in_dev(monkeypatch):
    """Startup must not run Base.metadata.create_all in production, while preserving dev behavior."""
    import app.main as main_module

    create_all_calls = []

    class DummyConn:
        async def run_sync(self, fn):
            create_all_calls.append(fn)

    class DummyEngine:
        @asynccontextmanager
        async def begin(self):
            yield DummyConn()

        async def dispose(self):
            return None

    async def fake_check_db_health():
        return False

    monkeypatch.setattr(main_module, "engine", DummyEngine())
    monkeypatch.setattr(main_module, "check_db_health", fake_check_db_health)

    # 1. Production: create_all must NOT be called
    monkeypatch.setattr(main_module.settings, "APP_ENV", "production")
    async with main_module.lifespan(main_module.app):
        pass
    assert len(create_all_calls) == 0

    # 2. Development: create_all IS called
    monkeypatch.setattr(main_module.settings, "APP_ENV", "development")
    async with main_module.lifespan(main_module.app):
        pass
    assert len(create_all_calls) == 1
