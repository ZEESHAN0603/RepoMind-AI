import uuid
from typing import Any, Dict
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.ai.exceptions import AIProviderError, ProviderErrorCategory
from app.core.exceptions import AppException
from app.core.logging import logger


def get_request_id(request: Request) -> str:
    """Helper to retrieve or generate correlation ID."""
    return getattr(request.state, "request_id", str(uuid.uuid4()))


def register_exception_handlers(app: FastAPI) -> None:
    """Registers centralized global exception handlers on the FastAPI application."""

    @app.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
        req_id = get_request_id(request)
        logger.warning(
            f"AppException: code={exc.code} status={exc.status_code} msg='{exc.message}' [req_id={req_id}]"
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                },
                "request_id": req_id,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        req_id = get_request_id(request)
        # Simplify validation errors into clear client-facing format
        cleaned_errors = []
        for err in exc.errors():
            loc = " -> ".join(str(item) for item in err.get("loc", []))
            cleaned_errors.append({
                "field": loc,
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "value_error"),
            })

        logger.info(f"Validation error on {request.url.path} [req_id={req_id}]")
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Input validation failed",
                    "details": cleaned_errors,
                },
                "request_id": req_id,
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        req_id = get_request_id(request)
        if isinstance(exc.detail, dict):
            code = str(exc.detail.get("code") or f"HTTP_{exc.status_code}")
            message = str(exc.detail.get("message") or exc.detail)
            details = exc.detail
        else:
            code = f"HTTP_{exc.status_code}"
            message = str(exc.detail)
            details = None
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": code,
                    "message": message,
                    "details": details,
                },
                "request_id": req_id,
            },
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(AIProviderError)
    async def ai_provider_exception_handler(request: Request, exc: AIProviderError) -> JSONResponse:
        req_id = get_request_id(request)
        status_map = {
            ProviderErrorCategory.AUTHENTICATION_ERROR: status.HTTP_502_BAD_GATEWAY,
            ProviderErrorCategory.CONNECTION_ERROR: status.HTTP_503_SERVICE_UNAVAILABLE,
            ProviderErrorCategory.TIMEOUT_ERROR: status.HTTP_504_GATEWAY_TIMEOUT,
            ProviderErrorCategory.RATE_LIMITED: status.HTTP_429_TOO_MANY_REQUESTS,
            ProviderErrorCategory.MODEL_NOT_FOUND: status.HTTP_502_BAD_GATEWAY,
            ProviderErrorCategory.INVALID_RESPONSE: status.HTTP_502_BAD_GATEWAY,
            ProviderErrorCategory.SERVER_ERROR: status.HTTP_502_BAD_GATEWAY,
        }
        http_status = exc.status_code if exc.category == ProviderErrorCategory.RATE_LIMITED else status_map.get(
            exc.category, status.HTTP_502_BAD_GATEWAY
        )
        logger.warning(
            "AIProviderError: category=%s provider=%s status=%s msg='%s' [req_id=%s]",
            exc.category.value,
            exc.provider,
            http_status,
            exc.message,
            req_id,
        )
        return JSONResponse(
            status_code=http_status,
            content={
                "error": {
                    "code": exc.category.value,
                    "message": exc.message,
                    "details": {"provider": exc.provider, "recoverable": exc.is_recoverable},
                },
                "request_id": req_id,
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        req_id = get_request_id(request)
        # Log complete trace securely on the server
        logger.exception(f"Unhandled exception on {request.method} {request.url.path} [req_id={req_id}]: {exc}")
        # Return generic safe message to client without leaking internal details
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An internal server error occurred. Please try again later.",
                    "details": None,
                },
                "request_id": req_id,
            },
        )
