"""Request-ID + envelope middleware (outermost user middleware)."""

from __future__ import annotations

import json
import time
import uuid

import structlog
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from services.apiserver.envelopes import error_envelope, is_envelope, ok

logger = structlog.get_logger("tidal.apiserver.access")

BYPASS_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/metrics",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/api/v1/docs",
        "/api/v1/redoc",
        "/api/v1/openapi.json",
    }
)
BYPASS_PREFIXES = ("/mcp", "/scim")
AUTH_PREFIX = "/api/v1/auth/"
HEADER_LIMIT = 128


def _request_id(request: Request) -> str:
    supplied = request.headers.get("x-request-id")
    if supplied and 0 < len(supplied) <= HEADER_LIMIT:
        return supplied
    return uuid.uuid4().hex


def _should_bypass(request: Request, response: Response) -> bool:
    path = request.url.path
    if path in BYPASS_PATHS or path.startswith(BYPASS_PREFIXES):
        return True
    if request.method == "OPTIONS" or response.status_code == 204:
        return True
    content_type = response.headers.get("content-type", "")
    return not content_type.startswith("application/json")


def _envelope_code(payload: dict) -> str:
    error = payload.get("error")
    if isinstance(error, dict) and error.get("code"):
        return str(error["code"])
    return "OK"


async def _read_json(response: Response) -> object | None:
    body = b"".join([chunk async for chunk in response.body_iterator])
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _rebuild(response: Response, payload: dict, request_id: str) -> Response:
    headers = dict(response.headers)
    headers.pop("content-length", None)
    headers["X-Request-ID"] = request_id
    return Response(
        content=json.dumps(payload, ensure_ascii=False).encode(),
        status_code=response.status_code,
        headers=headers,
    )


def _decorate(response: Response, request: Request, request_id: str) -> None:
    response.headers["X-Request-ID"] = request_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith(AUTH_PREFIX) or response.status_code == 401:
        response.headers.setdefault("Cache-Control", "no-store")


async def _envelope_if_needed(
    request: Request, response: Response, request_id: str
) -> tuple[Response, str]:
    if _should_bypass(request, response):
        return response, "OK" if response.status_code < 400 else "ERROR"
    payload = await _read_json(response)
    if payload is None:
        # The iterator was either empty or not JSON; rebuild an empty body so
        # the consumed iterator cannot leak a blank response.
        return _rebuild(response, {}, request_id), (
            "OK" if response.status_code < 400 else "ERROR"
        )
    if isinstance(payload, dict) and is_envelope(payload):
        return _rebuild(response, payload, request_id), _envelope_code(payload)
    return _rebuild(response, ok(payload), request_id), "OK"


def _internal_response(request_id: str) -> Response:
    return Response(
        content=json.dumps(
            error_envelope("INTERNAL", "internal error"), ensure_ascii=False
        ).encode(),
        status_code=500,
        media_type="application/json",
        headers={
            "X-Request-ID": request_id,
            "X-Content-Type-Options": "nosniff",
        },
    )


class EnvelopeMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        request_id = _request_id(request)
        request.state.request_id = request_id
        status_code, code = 500, "INTERNAL"
        try:
            response = await call_next(request)
            status_code = response.status_code
            _decorate(response, request, request_id)
            response, code = await _envelope_if_needed(request, response, request_id)
            return response
        except Exception:
            logger.exception("middleware_failure", request_id=request_id)
            stripped = _internal_response(request_id)
            return stripped
        finally:
            elapsed = time.perf_counter() - started
            route = request.scope.get("route")
            route_path = getattr(route, "path", request.url.path)
            metrics = getattr(request.app.state, "metrics", None)
            if metrics is not None:
                metrics.observe(
                    method=request.method,
                    route=route_path,
                    status=status_code,
                    code=code,
                    seconds=elapsed,
                )
            logger.info(
                "http_request",
                request_id=request_id,
                route=route_path,
                method=request.method,
                status=status_code,
                code=code,
                duration_ms=round(elapsed * 1000, 2),
            )


def install_middleware(app: FastAPI) -> None:
    app.add_middleware(EnvelopeMiddleware)