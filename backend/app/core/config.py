import json
from typing import List, Union
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    SUPABASE_SERVICE_ROLE_KEY: str = ""

    # Security & Authentication (JWT)
    JWT_SECRET: str = "repomind-super-secret-development-key-change-in-production-min-32-chars"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Logging
    LOG_LEVEL: str = "INFO"

    # Workspace & Storage Configuration
    STORAGE_DIR: str = "./storage"
    MAX_UPLOAD_SIZE_BYTES: int = 52428800  # 50 MB
    MAX_UNCOMPRESSED_SIZE_BYTES: int = 262144000  # 250 MB
    MAX_EXTRACT_FILE_COUNT: int = 10000

    # Durable Object Storage (Backblaze B2 / S3-compatible)
    B2_ENDPOINT_URL: str = ""
    B2_REGION: str = "us-west-004"
    B2_BUCKET_NAME: str = ""
    B2_KEY_ID: str = ""
    B2_APPLICATION_KEY: str = ""
    B2_KEY_PREFIX: str = "repomind"
    B2_MAX_FILE_SIZE_BYTES: int = 2097152  # 2 MB per source file
    B2_MAX_SNAPSHOT_SIZE_BYTES: int = 104857600  # 100 MB per snapshot archive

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

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
