import contextvars
import json
import logging
import re
import sys
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Optional

# Request/Job correlation context variables
request_id_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("request_id", default=None)
correlation_id_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("correlation_id", default=None)
operation_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("operation", default=None)
service_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("service", default="repomind-api")

_REDACTED = "[REDACTED]"

_REDACTION_PATTERNS = [
    # PEM private-key blocks (multiline or single-line, complete or truncated)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Bearer / Basic Authorization headers
    (re.compile(r"(?i)(authorization\s*[:=]\s*['\"]?)(bearer\s+|basic\s+)?([^\s'\",;]+)"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+/=]{8,})"), r"\1[REDACTED]"),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), _REDACTED),
    # GitHub tokens
    (re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9_]{12,}\b"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), _REDACTED),
    # NVIDIA / AWS / generic API keys
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}\b"), _REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _REDACTED),
    # URLs with embedded credentials (e.g. postgresql+asyncpg://user:pass@host)
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s/]+)(@)"), r"\1[REDACTED]\3"),
    # Key=value or JSON-style secrets
    (
        re.compile(
            r"(?i)(['\"]?(?:password|passwd|secret|jwt_secret|api_key|apikey|access_token|refresh_token|"
            r"client_secret|private_key|application_key|b2_application_key|b2_key_id|encryption_key|"
            r"github_token_encryption_key|webhook_secret|service_role_key|anon_key|database_url|"
            r"ops_health_token|ops_token|health_token|internal_token|admin_token|bearer_token|"
            r"session_token|csrf_token|signing_key|master_key)['\"]?"
            r"\s*[:=]\s*['\"]?)([^\s'\",}\]]+)"
        ),
        r"\1[REDACTED]",
    ),
]


def redact_sensitive_text(value: Any) -> str:
    """Redacts credentials, PEM private keys, tokens, URLs with passwords, and secrets from log text."""
    text = str(value) if value is not None else ""
    if not text:
        return ""
    for pattern, replacement in _REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    try:
        from app.core.config import settings

        ops_token = (getattr(settings, "OPS_HEALTH_TOKEN", "") or "").strip()
        if len(ops_token) >= 8 and ops_token in text:
            text = text.replace(ops_token, _REDACTED)
    except Exception:
        pass
    return text


def format_redacted_exception(exc: BaseException) -> str:
    """Formats an exception chain and traceback with all sensitive substrings redacted."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return redact_sensitive_text(tb)


class RedactingStructuredFormatter(logging.Formatter):
    """Formats logs as redacted structured JSON or text with correlation metadata."""

    def __init__(self, *, use_json: bool = True, service_name: str = "repomind-api") -> None:
        super().__init__()
        self.use_json = use_json
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
        svc = getattr(record, "service", None) or service_ctx.get() or self.service_name
        req_id = getattr(record, "request_id", None) or request_id_ctx.get()
        corr_id = getattr(record, "correlation_id", None) or correlation_id_ctx.get() or req_id
        op = getattr(record, "operation", None) or operation_ctx.get()

        msg = redact_sensitive_text(record.getMessage())
        error_text: Optional[str] = None
        if record.exc_info and record.exc_info[1] is not None:
            error_text = redact_sensitive_text(self.formatException(record.exc_info))
        elif getattr(record, "error", None):
            error_text = redact_sensitive_text(record.error)

        if self.use_json:
            payload: Dict[str, Any] = {
                "timestamp": ts,
                "severity": record.levelname,
                "service": svc,
                "logger": record.name,
                "request_id": req_id,
                "correlation_id": corr_id,
                "operation": op,
                "message": msg,
            }
            if error_text:
                payload["error"] = error_text
            return json.dumps(payload, ensure_ascii=False)

        parts = [
            ts,
            f"{record.levelname:<7}",
            svc,
            record.name,
            f"req_id={req_id or '-'}",
            f"corr_id={corr_id or '-'}",
            f"op={op or '-'}",
            msg,
        ]
        if error_text:
            parts.append(f"error={error_text}")
        return " | ".join(parts)


def setup_logging(
    log_level: str = "INFO",
    *,
    log_format: str = "json",
    service_name: str = "repomind-api",
) -> logging.Logger:
    """Configures structured, redacted logging without duplicate handlers."""
    numeric_level = getattr(logging, (log_level or "INFO").upper(), logging.INFO)
    use_json = (log_format or "json").strip().lower() == "json"

    service_ctx.set(service_name)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingStructuredFormatter(use_json=use_json, service_name=service_name))

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(numeric_level)
    root.addHandler(handler)

    # Silence overly verbose external loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    app_logger = logging.getLogger("repomind")
    app_logger.handlers.clear()
    app_logger.propagate = True
    app_logger.setLevel(numeric_level)
    return app_logger


logger = logging.getLogger("repomind")
