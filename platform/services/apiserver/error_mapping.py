"""Domain/HTTP exceptions -> uniform envelope responses (Spec 04 section 4.3)."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError as PydanticValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from services.apiserver.envelopes import error_envelope
from tidal.errors import (
    AuthError,
    Conflict,
    ForbiddenError,
    InvalidTransition,
    NotFound,
    PreemptedError,
    QuotaExceeded,
    TidalError,
    UpstreamError,
    ValidationError,
    WindowClosed,
)

logger = structlog.get_logger("tidal.apiserver.errors")

CUSTOM_CODES = {
    "idempotency_conflict": "IDEMPOTENCY_CONFLICT",
    "idempotency_forbidden": "IDEMPOTENCY_FORBIDDEN",
    "rate_limited": "RATE_LIMITED",
    "invalid_transition": "INVALID_TRANSITION",
    "window_closed": "WINDOW_CLOSED",
    "auth_required": "AUTH_REQUIRED",
    "token_invalid": "TOKEN_INVALID",
    # --- E1 policy/tenancy codes (Spec 10 §8) -----------------------------
    "policy_denied": "POLICY_DENIED",
    "export_control_denied": "EXPORT_CONTROL_DENIED",
    "sovereignty_violation": "SOVEREIGNTY_VIOLATION",
    "policy_unavailable": "POLICY_UNAVAILABLE",
    "namespace_pool_exhausted": "NAMESPACE_POOL_EXHAUSTED",
    # --- E6b self-service codes -------------------------------------------
    "pat_scope_denied": "PAT_SCOPE_DENIED",
    "connector_forbidden": "CONNECTOR_FORBIDDEN",
    "tool_not_allowed": "TOOL_NOT_ALLOWED",
    "credential_forbidden": "CREDENTIAL_FORBIDDEN",
    "confirmation_required": "CONFIRMATION_REQUIRED",
    "audit_unavailable": "AUDIT_UNAVAILABLE",
}

HTTP_CODES = {
    400: "VALIDATION_ERROR",
    401: "AUTH_REQUIRED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    429: "RATE_LIMITED",
    502: "UPSTREAM_ERROR",
}


def map_tidal_error(exc: TidalError) -> tuple[int, str, str]:
    """Return ``(status, code, message)`` for a domain error."""

    if isinstance(exc, PreemptedError):
        return 500, "INTERNAL", "internal error"
    if isinstance(exc, InvalidTransition):
        return 409, "INVALID_TRANSITION", exc.message or "invalid transition"
    if isinstance(exc, WindowClosed):
        return 409, "WINDOW_CLOSED", exc.message or exc.code
    if isinstance(exc, AuthError):
        code = CUSTOM_CODES.get(exc.code.lower(), "AUTH_REQUIRED")
        return 401, code, exc.message or "authentication failed"
    if isinstance(exc, ForbiddenError):
        code = CUSTOM_CODES.get(exc.code.lower(), "FORBIDDEN")
        return 403, code, exc.message or "forbidden"
    if isinstance(exc, NotFound):
        return 404, "NOT_FOUND", exc.message or "not found"
    if isinstance(exc, QuotaExceeded):
        code = CUSTOM_CODES.get(exc.code.lower(), "QUOTA_EXCEEDED")
        return 429, code, exc.message or "quota exceeded"
    if isinstance(exc, Conflict):
        code = CUSTOM_CODES.get(exc.code.lower(), "CONFLICT")
        return 409, code, exc.message or "conflict"
    if isinstance(exc, ValidationError):
        return 400, "VALIDATION_ERROR", exc.message or "validation failed"
    if isinstance(exc, UpstreamError):
        return 502, "UPSTREAM_ERROR", exc.message or "upstream error"
    return 500, "INTERNAL", "internal error"


async def pydantic_error_handler(
    request: Request, exc: PydanticValidationError
) -> JSONResponse:
    request.state.enveloped = True
    details = [
        {
            "loc": [str(part) for part in error.get("loc", ())],
            "type": str(error.get("type", "value_error")),
            "msg": str(error.get("msg", "invalid value")),
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=400,
        content=error_envelope("VALIDATION_ERROR", "request validation failed", details),
    )


def sanitize_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Keep only ``loc``/``type``/``msg``; never echo input values."""

    details: list[dict[str, Any]] = []
    for error in exc.errors():
        details.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "type": str(error.get("type", "value_error")),
                "msg": str(error.get("msg", "invalid value")),
            }
        )
    return details


async def tidal_error_handler(request: Request, exc: TidalError) -> JSONResponse:
    request.state.enveloped = True
    status, code, message = map_tidal_error(exc)
    if status >= 500:
        logger.error("domain_error", code=code, error=str(exc))
    return JSONResponse(
        status_code=status,
        content=error_envelope(code, message, getattr(exc, "details", None)),
    )


async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    request.state.enveloped = True
    return JSONResponse(
        status_code=400,
        content=error_envelope(
            "VALIDATION_ERROR",
            "request validation failed",
            details=sanitize_errors(exc),
        ),
    )


async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
    request.state.enveloped = True
    code = HTTP_CODES.get(exc.status_code, "HTTP_ERROR")
    message = exc.detail if isinstance(exc.detail, str) else "request failed"
    headers = dict(exc.headers or {})
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(code, message),
        headers=headers,
    )


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    request.state.enveloped = True
    logger.exception("unhandled_error", path=request.url.path)
    return JSONResponse(status_code=500, content=error_envelope("INTERNAL", "internal error"))


def install_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(TidalError, tidal_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(PydanticValidationError, pydantic_error_handler)
    app.add_exception_handler(HTTPException, http_error_handler)
    app.add_exception_handler(Exception, internal_error_handler)