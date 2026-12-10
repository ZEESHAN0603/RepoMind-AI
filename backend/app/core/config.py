import ipaddress
import json
import os
from typing import List, Union
from urllib.parse import urlparse
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_DEV_JWT_SECRET = "repomind-super-secret-development-key-change-in-production-min-32-chars"
_INSECURE_SECRET_MARKERS = (
    "replace-this",
    "change-in-production",
    "changeme",
    "change-me",
    "placeholder",
    "your-secret",
    "example",
    "dev-secret",
)


def _is_insecure_secret(value: str) -> bool:
    """Returns True if a secret is empty, too short, default, or a known placeholder."""
    cleaned = (value or "").strip()
    if not cleaned or len(cleaned) < 32:
        return True
    if cleaned == DEFAULT_DEV_JWT_SECRET:
        return True
    lowered = cleaned.lower()
    if lowered in {"secret", "jwt-secret", "password", "default", "repomind"}:
        return True
    if any(marker in lowered for marker in _INSECURE_SECRET_MARKERS):
        return True
    if len(set(cleaned)) < 8:
        return True
    return False


class Settings(BaseSettings):
    """Centralized application settings using Pydantic Settings."""

    # Application Information
    APP_NAME: str = "RepoMind"
    APP_VERSION: str = "0.1.0"
    APP_TAGLINE: str = "Understand any codebase. Trace every connection. Explain every flow."
    APP_ENV: str = "development"
    DEBUG: bool = True
    PORT: int = 8000
    HOST: str = "127.0.0.1"
    RATE_LIMIT_ENABLED: bool = True

    # URLs & CORS
    BACKEND_URL: str = "http://localhost:8000"
    FRONTEND_URL: str = "http://localhost:3000"
    ALLOWED_ORIGINS: Union[List[str], str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    ALLOWED_HOSTS: Union[List[str], str] = [
        "localhost",
        "127.0.0.1",
        "test",
        "testserver",
    ]

    # Database Configuration (Supabase Managed PostgreSQL)
    # Uses asyncpg for Supabase PostgreSQL
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800

    # Supabase Specific Configuration
    SUPABASE_URL: str = ""
    SUPABASE_ANON_KEY: str = ""

    # Security & Authentication (JWT)
    JWT_SECRET: str = DEFAULT_DEV_JWT_SECRET
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Logging & Monitoring
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"  # "json" or "text"
    LOG_SERVICE_NAME: str = "repomind-api"

    # Distributed Rate Limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_AUTH_PER_WINDOW: int = 15
    RATE_LIMIT_INGEST_PER_WINDOW: int = 20
    RATE_LIMIT_CHAT_PER_WINDOW: int = 60
    RATE_LIMIT_ANALYSIS_PER_WINDOW: int = 60
    RATE_LIMIT_GITHUB_PER_WINDOW: int = 30
    RATE_LIMIT_OPS_PER_WINDOW: int = 30
    RATE_LIMIT_FAIL_OPEN_DEFAULT: bool = False
    RATE_LIMIT_BUCKET_CLEANUP_ENABLED: bool = True
    RATE_LIMIT_BUCKET_TTL_SECONDS: int = 3600
    RATE_LIMIT_BUCKET_CLEANUP_BATCH_SIZE: int = 500
    TRUSTED_PROXY_IPS: Union[List[str], str] = []

    # Internal Operations Health Endpoint Authentication
    OPS_HEALTH_TOKEN: str = ""

    # Worker Heartbeat & Storage Cleanup Recovery
    WORKER_HEARTBEAT_STALE_SECONDS: int = 90
    CLEANUP_SWEEP_ENABLED: bool = False  # Disabled by default until staging verification
    CLEANUP_SWEEP_BATCH_SIZE: int = 20
    CLEANUP_RETRY_MAX_ATTEMPTS: int = 5
    CLEANUP_RETRY_BASE_DELAY_SECONDS: float = 30.0
    CLEANUP_RETRY_MAX_DELAY_SECONDS: float = 3600.0

    # Workspace & Storage Configuration
    STORAGE_DIR: str = "./storage"
    MAX_UPLOAD_SIZE_BYTES: int = 52428800  # 50 MB
    MAX_UNCOMPRESSED_SIZE_BYTES: int = 262144000  # 250 MB
    MAX_EXTRACT_FILE_COUNT: int = 10000

    # Durable Ingestion Queue & Worker Configuration
    INGESTION_JOB_MAX_RETRIES: int = 3
    INGESTION_RETRY_BASE_DELAY_SECONDS: float = 5.0
    INGESTION_RETRY_MAX_DELAY_SECONDS: float = 120.0
    INGESTION_WORKER_POLL_INTERVAL_SECONDS: float = 2.0
    INGESTION_STALE_JOB_TIMEOUT_SECONDS: int = 300
    INGESTION_INLINE_FALLBACK: bool = True

    # Per-User Quotas & Usage Limits
    # Shared Global Storage Budget & Dynamic Per-User Quotas
    GLOBAL_STORAGE_BUDGET_BYTES: int = 10737418240  # 10 GiB shared application storage budget
    QUOTA_USER_MAX_SHARE_RATIO: float = 0.5  # Max share of global budget one user can consume
    STORAGE_RESERVATION_TTL_SECONDS: int = 1800  # 30 min TTL for pending upload reservations
    QUOTA_MAX_REPOSITORIES: int = 20
    QUOTA_MAX_REPOSITORY_SIZE_BYTES: int = 262144000  # 250 MB
    QUOTA_MAX_SNAPSHOT_SIZE_BYTES: int = 104857600  # 100 MB
    QUOTA_MAX_MONTHLY_INGESTIONS: int = 100
    QUOTA_MAX_STORAGE_BYTES: int = 1073741824  # 1 GB per-user ceiling
    QUOTA_MAX_CONCURRENT_JOBS: int = 3

    # Durable Object Storage (Backblaze B2 / S3-compatible)
    B2_ENDPOINT_URL: str = ""
    B2_REGION: str = "us-west-004"
    B2_BUCKET_NAME: str = ""
    B2_KEY_ID: str = ""
    B2_APPLICATION_KEY: str = ""
    B2_KEY_PREFIX: str = "repomind"
    B2_MAX_FILE_SIZE_BYTES: int = 2097152  # 2 MB per source file
    B2_MAX_SNAPSHOT_SIZE_BYTES: int = 104857600  # 100 MB per snapshot archive
    SNAPSHOT_RETENTION_ENABLED: bool = True
    SNAPSHOT_RETENTION_MAX_COUNT: int = 10
    SNAPSHOT_RETENTION_MAX_AGE_DAYS: int = 21
    RETENTION_SWEEP_BATCH_SIZE: int = 50
    RETENTION_SWEEP_INTERVAL_TICKS: int = 30
    B2_MAX_RETRIES: int = 3
    B2_RETRY_BASE_DELAY_SECONDS: float = 0.5
    B2_RETRY_MAX_DELAY_SECONDS: float = 10.0
    B2_REQUEST_TIMEOUT_SECONDS: float = 60.0
    B2_CONNECT_TIMEOUT_SECONDS: float = 10.0

    # GitHub Integration (GitHub App + legacy OAuth/PAT fallback)
    GITHUB_APP_ID: str = ""
    GITHUB_PRIVATE_KEY: str = ""
    GITHUB_PRIVATE_KEY_BASE64: str = ""
    GITHUB_PRIVATE_KEY_PATH: str = ""
    GITHUB_APP_SLUG: str = ""
    GITHUB_WEBHOOK_SECRET: str = ""
    GITHUB_CLIENT_ID: str = ""
    GITHUB_CLIENT_SECRET: str = ""
    GITHUB_TOKEN_ENCRYPTION_KEY: str = ""  # If empty, derived safely from JWT_SECRET

    # File Discovery Exclusions
    DEFAULT_IGNORE_DIRS: List[str] = [
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        "out",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        "coverage",
        "vendor",
        "target",
        "bin",
        "obj",
        "site-packages",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".idea",
        ".vscode",
    ]

    # NVIDIA NIM AI Provider Configuration
    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_CHAT_MODEL: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    NVIDIA_EMBEDDING_MODEL: str = "nvidia/nemotron-3.5-embed-1b"
    NVIDIA_RERANK_MODEL: str = "nvidia/nemotron-3.5-rerank-1b"
    NVIDIA_RERANK_URL: str = ""
    NVIDIA_EMBEDDING_DIMENSION: int = 2048
    NVIDIA_RERANK_ENABLED: bool = True
    NVIDIA_RERANK_CANDIDATE_COUNT: int = 18
    NVIDIA_RERANK_TOP_N: int = 6
    NVIDIA_TIMEOUT_SECONDS: float = 45.0
    NVIDIA_CONNECT_TIMEOUT_SECONDS: float = 10.0
    NVIDIA_MAX_RETRIES: int = 1
    NVIDIA_RETRY_BACKOFF_SECONDS: float = 0.5

    @property
    def effective_database_url(self) -> str:
        """
        Returns a normalized database URL compatible with SQLAlchemy 2.0 Async (asyncpg).
        Normalizes 'postgres://' or 'postgresql://' prefixes to 'postgresql+asyncpg://'.
        Preserves SQLite URLs and already-specified async driver schemes.
        """
        url = (self.DATABASE_URL or "").strip()
        if url.startswith("postgresql://"):
            return "postgresql+asyncpg://" + url[len("postgresql://"):]
        elif url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://"):]
        return url

    @property
    def effective_nvidia_base_url(self) -> str:
        """Returns the normalized NVIDIA NIM base URL without trailing slash."""
        return self.NVIDIA_BASE_URL.strip().rstrip("/")

    @property
    def effective_nvidia_rerank_url(self) -> str:
        """Returns the configured reranking endpoint URL or the NVIDIA NIM default for the model."""
        if self.NVIDIA_RERANK_URL.strip():
            return self.NVIDIA_RERANK_URL.strip()
        model_id = self.NVIDIA_RERANK_MODEL.strip()
        return f"https://ai.api.nvidia.com/v1/retrieval/{model_id}/reranking"

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, str) and v.startswith("["):
            try:
                return json.loads(v)
            except Exception:
                return [v]
        elif isinstance(v, list):
            return v
        return []

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            raw = v.strip()
            if not raw:
                return []
            if raw.startswith("["):
                try:
                    items = json.loads(raw)
                except Exception as exc:
                    raise ValueError(f"Invalid ALLOWED_HOSTS JSON list: {exc}") from exc
            else:
                items = [i.strip() for i in raw.split(",") if i.strip()]
        elif isinstance(v, list):
            items = [str(i).strip() for i in v if str(i).strip()]
        else:
            items = []

        cleaned: List[str] = []
        for item in items:
            host = item.strip()
            if "://" in host:
                parsed = urlparse(host)
                host = parsed.hostname or ""
            if host and host not in cleaned:
                cleaned.append(host)
        return cleaned

    @property
    def effective_allowed_hosts(self) -> List[str]:
        """Returns configured allowed hosts, plus non-local BACKEND_URL or RENDER_EXTERNAL_HOSTNAME."""
        hosts = list(self.ALLOWED_HOSTS) if isinstance(self.ALLOWED_HOSTS, list) else self.parse_allowed_hosts(self.ALLOWED_HOSTS)
        backend_host = urlparse((self.BACKEND_URL or "").strip()).hostname
        if backend_host and backend_host not in {"localhost", "127.0.0.1"} and backend_host not in hosts:
            hosts.append(backend_host)
        render_host = (os.environ.get("RENDER_EXTERNAL_HOSTNAME") or "").strip()
        if render_host and render_host not in hosts:
            hosts.append(render_host)
        return hosts

    @property
    def api_docs_enabled(self) -> bool:
        """Disables Swagger/ReDoc/OpenAPI schema when APP_ENV=production and DEBUG=false."""
        is_prod = (self.APP_ENV or "").strip().lower() == "production"
        return not (is_prod and not self.DEBUG)

    @field_validator("TRUSTED_PROXY_IPS", mode="before")
    @classmethod
    def parse_trusted_proxy_ips(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            raw = v.strip()
            if not raw:
                return []
            if raw.startswith("["):
                try:
                    items = json.loads(raw)
                except Exception as exc:
                    raise ValueError(f"Invalid TRUSTED_PROXY_IPS JSON list: {exc}") from exc
            else:
                items = [i.strip() for i in raw.split(",") if i.strip()]
        elif isinstance(v, list):
            items = [str(i).strip() for i in v if str(i).strip()]
        else:
            items = []

        validated: List[str] = []
        for item in items:
            try:
                net = ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid trusted proxy IP/CIDR '{item}': {exc}") from exc
            validated.append(str(net))
        return validated

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Enforces strong, independent secrets when running in production."""
        if (self.APP_ENV or "").strip().lower() == "production":
            jwt_secret = (self.JWT_SECRET or "").strip()
            if _is_insecure_secret(jwt_secret):
                raise ValueError(
                    "JWT_SECRET must be set to a strong, non-default secret (at least 32 characters) when APP_ENV=production."
                )

            enc_key = (self.GITHUB_TOKEN_ENCRYPTION_KEY or "").strip()
            if _is_insecure_secret(enc_key):
                raise ValueError(
                    "GITHUB_TOKEN_ENCRYPTION_KEY must be set to an independent, strong key (at least 32 characters) when APP_ENV=production."
                )
            if enc_key == jwt_secret:
                raise ValueError(
                    "GITHUB_TOKEN_ENCRYPTION_KEY must be independent from JWT_SECRET when APP_ENV=production."
                )

            ops_token = (self.OPS_HEALTH_TOKEN or "").strip()
            if _is_insecure_secret(ops_token):
                raise ValueError(
                    "OPS_HEALTH_TOKEN must be set to a strong, non-default secret (at least 32 characters) when APP_ENV=production."
                )
            if ops_token in {jwt_secret, enc_key}:
                raise ValueError(
                    "OPS_HEALTH_TOKEN must be independent from JWT_SECRET and GITHUB_TOKEN_ENCRYPTION_KEY when APP_ENV=production."
                )
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
