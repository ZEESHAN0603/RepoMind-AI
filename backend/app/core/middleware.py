import time
import uuid
from typing import Callable
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.logging import (
    correlation_id_ctx,
    logger,
    operation_ctx,
    request_id_ctx,
)


class RequestCorrelationMiddleware(BaseHTTPMiddleware):
    """Middleware that assigns a Correlation ID to each request, binds logging context, and logs duration."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        operation = f"{request.method} {request.url.path}"

        req_token = request_id_ctx.set(request_id)
        corr_token = correlation_id_ctx.set(request_id)
        op_token = operation_ctx.set(operation)

        start_time = time.perf_counter()
        try:
            response = await call_next(request)
            process_time_ms = (time.perf_counter() - start_time) * 1000
            response.headers["X-Request-ID"] = request_id

            logger.info(
                f"{request.method} {request.url.path} - status={response.status_code} "
                f"latency={process_time_ms:.2f}ms [req_id={request_id}]"
            )
            return response
        finally:
            request_id_ctx.reset(req_token)
            correlation_id_ctx.reset(corr_token)
            operation_ctx.reset(op_token)
