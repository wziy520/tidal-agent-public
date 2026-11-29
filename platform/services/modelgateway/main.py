"""FastAPI application for the OpenAI-compatible model gateway (port 8004)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError as PydanticValidationError

from services.modelgateway.auth import (
    Principal,
    principal_from_virtual_key,
    require_tenant_header,
    verify_with_settings,
)
from services.modelgateway.config import ModelGatewaySettings, load_endpoint_set
from services.modelgateway.errors import OpenAIError, from_tidal_error
from services.modelgateway.metrics import GatewayMetrics
from services.modelgateway.routing import list_models_payload
from services.modelgateway.schemas import (
    MAX_REQUEST_BYTES,
    ChatCompletionRequest,
    EndpointSet,
)
from services.modelgateway.service import ChatService
from services.modelgateway.sovereignty_check import guard_startup
from tidal.errors import TidalError
from tidal.models import UsageRecord  # noqa: F401 - re-exported for typing clarity
from tidal.sovereignty import SovereigntyProfile, SovereigntySettings


def create_app(
    settings: ModelGatewaySettings | None = None,
    *,
    endpoint_set: EndpointSet | None = None,
    usage_repo=None,
    redis=None,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    metrics=None,
    rng=None,
    clock=None,
    audit=None,
    virtual_keys=None,
    sovereignty_profile: SovereigntyProfile | None = None,
    sovereignty_environ: Mapping[str, str] | None = None,
    sovereignty_resolver: Callable[[str], Sequence[str]] | None = None,
) -> FastAPI:
    settings = settings or ModelGatewaySettings()
    endpoints = endpoint_set or load_endpoint_set(settings)
    if usage_repo is None:
        from tidal.adapters.memory import MemoryUsageRepo

        usage_repo = MemoryUsageRepo()
    metrics = metrics or GatewayMetrics()
    service = ChatService(
        settings,
        endpoints,
        usage_repo=usage_repo,
        redis=redis,
        metrics=metrics,
        http_client=http_client,
        transport=transport,
        rng=rng,
        clock=clock,
        audit=audit,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN202, ARG001
        if settings.sovereignty_startup_check:
            guard_startup(
                endpoint_set=endpoints,
                profile=sovereignty_profile
                or SovereigntySettings().profile(),
                environ=sovereignty_environ or dict(os.environ),
                resolver=sovereignty_resolver,
            )
        yield
        await service.aclose()

    app = FastAPI(title="tidal-model-gateway", version="0.1.0", lifespan=lifespan)
    app.state.service = service
    app.state.settings = settings
    app.state.endpoints = endpoints
    app.state.metrics = metrics
    app.state.virtual_keys = virtual_keys

    _install_error_handlers(app)
    _install_routes(app)
    return app


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(OpenAIError)
    async def _openai_error(_request: Request, exc: OpenAIError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers())

    @app.exception_handler(TidalError)
    async def _tidal_error(_request: Request, exc: TidalError) -> JSONResponse:
        mapped = from_tidal_error(exc)
        return JSONResponse(mapped.body(), status_code=mapped.status, headers=mapped.headers())


def _install_routes(app: FastAPI) -> None:
    _install_health_routes(app)
    _install_model_routes(app)


def _install_health_routes(app: FastAPI) -> None:
    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        settings: ModelGatewaySettings = request.app.state.settings
        endpoints: EndpointSet = request.app.state.endpoints
        if settings.mock or endpoints.is_mock:
            return JSONResponse({"status": "ok", "mode": "mock"})
        if endpoints.enabled_endpoints():
            return JSONResponse(
                {"status": "ok", "endpoints": [e.name for e in endpoints.enabled_endpoints()]}
            )
        return JSONResponse(
            {
                "status": "unavailable",
                "missing_api_key_envs": list(_missing_key_envs(endpoints)),
            },
            status_code=503,
        )

    @app.get("/metrics")
    async def metrics_endpoint(request: Request) -> Response:
        sink = request.app.state.metrics
        body = sink.render() if hasattr(sink, "render") else b""
        return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")


def _missing_key_envs(endpoints: EndpointSet) -> tuple[str, ...]:
    if endpoints.missing_api_key_envs:
        return endpoints.missing_api_key_envs
    return tuple(
        sorted(
            {
                endpoint.api_key_env
                for endpoint in endpoints.endpoints
                if not endpoint.enabled and endpoint.api_key_env
            }
        )
    )


def _install_model_routes(app: FastAPI) -> None:
    @app.get("/v1/models")
    async def models(request: Request) -> dict:
        principal = await _authenticate(request)
        service: ChatService = request.app.state.service
        endpoints: EndpointSet = request.app.state.endpoints
        return list_models_payload(
            endpoints.enabled_endpoints(),
            service.healthy_endpoint_names(),
            allowed_models=principal.allowed_models,
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        principal = await _authenticate(request)
        chat_request = await _parse_chat_request(request)
        service: ChatService = request.app.state.service
        if chat_request.stream:
            return _stream_response(await service.stream(principal, chat_request))
        outcome = await service.complete(principal, chat_request)
        return JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers)


def _stream_response(outcome) -> StreamingResponse:  # noqa: ANN001
    headers = dict(outcome.headers)
    headers.setdefault("content-type", "text/event-stream; charset=utf-8")
    return StreamingResponse(
        outcome.chunks, media_type="text/event-stream", headers=headers
    )


VIRTUAL_KEY_PREFIX = "tvk_"


async def _authenticate(request: Request) -> Principal:
    settings: ModelGatewaySettings = request.app.state.settings
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise OpenAIError(
            "missing bearer token",
            status=401,
            error_type="authentication_error",
            code="invalid_token",
        )
    token = header[len("bearer ") :].strip()
    if token.startswith(VIRTUAL_KEY_PREFIX):
        principal = await _authenticate_virtual_key(request, token)
    else:
        principal = verify_with_settings(token, settings)
    require_tenant_header(principal, request.headers.get("x-tidal-tenant"))
    return principal


async def _authenticate_virtual_key(request: Request, token: str) -> Principal:
    """Validate an issued ``tvk_`` token against the virtual-key registry.

    The registry enforces expiry + transitive revocation (root/tenant revoke
    invalidates task keys).  Without a wired registry the token is refused
    rather than treated as a JWT.  Sync (in-memory) and async (Redis) registries
    are both supported.
    """

    registry = getattr(request.app.state, "virtual_keys", None)
    if registry is None:
        raise OpenAIError(
            "virtual keys are not enabled on this gateway",
            status=401,
            error_type="authentication_error",
            code="invalid_token",
        )
    key = registry.resolve_active(token)
    if hasattr(key, "__await__"):
        key = await key
    if key is None:
        raise OpenAIError(
            "virtual key is invalid, expired or revoked",
            status=401,
            error_type="authentication_error",
            code="invalid_token",
        )
    return principal_from_virtual_key(key)


def _request_too_large() -> OpenAIError:
    return OpenAIError(
        f"request body exceeds {MAX_REQUEST_BYTES} bytes",
        status=413,
        code="request_too_large",
    )


def _reject_oversized_declaration(request: Request) -> None:
    declared = request.headers.get("content-length")
    if declared is None:
        return
    try:
        length = int(declared)
    except ValueError as exc:
        raise OpenAIError(
            "invalid Content-Length header", status=400, code="invalid_request"
        ) from exc
    if length > MAX_REQUEST_BYTES:
        raise _request_too_large()


async def _read_body_capped(request: Request) -> bytes:
    """Read the body incrementally so chunked uploads cannot exhaust memory."""

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise _request_too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def _parse_chat_request(request: Request) -> ChatCompletionRequest:
    _reject_oversized_declaration(request)
    raw = await _read_body_capped(request)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OpenAIError(
            "request body is not valid JSON", status=400, code="invalid_json"
        ) from exc
    if not isinstance(data, dict):
        raise OpenAIError(
            "request body must be a JSON object", status=400, code="invalid_request"
        )
    try:
        return ChatCompletionRequest.model_validate(data)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        raise OpenAIError(
            first.get("msg", "invalid request"),
            status=400,
            code="invalid_request",
            param=".".join(str(part) for part in first.get("loc", ())) or None,
        ) from exc


def build_app(settings: ModelGatewaySettings | None = None) -> FastAPI:
    """Production assembly: shared Redis budgets + virtual-key registry."""

    from services.modelgateway.virtual_keys import RedisVirtualKeyRegistry

    settings = settings or ModelGatewaySettings()
    redis = None
    virtual_keys = None
    if settings.redis_url:
        from redis import asyncio as redis_asyncio

        redis = redis_asyncio.from_url(
            settings.redis_url, decode_responses=True
        )
        virtual_keys = RedisVirtualKeyRegistry(redis)
    return create_app(settings, redis=redis, virtual_keys=virtual_keys)


app = build_app()