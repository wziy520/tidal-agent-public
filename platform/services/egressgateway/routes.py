"""Internal HTTP API for the egress gateway decision service."""

from __future__ import annotations

import base64
import binascii
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from services.egressgateway.audit import (
    JsonlEgressAuditSink,
    MemoryEgressAuditSink,
)
from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.fqdn import DnsResolver
from services.egressgateway.policy import EgressPolicyEngine, EgressRequest
from services.egressgateway.proxy import start_proxy_server
from services.egressgateway.selfcheck import enforce_startup, run_startup_checks

__all__ = ["EgressCheckBody", "create_app"]


class EgressCheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    task_id: str | None = None
    method: str = Field(min_length=1)
    url: str = Field(min_length=1)
    sni: str | None = None
    body_b64: str | None = None
    data_level: str = "L2"


def _ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": None}


def _error(code: str, message: str, details: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"success": False, "data": None, "error": error, "meta": None}


def _decode_body(value: str | None) -> bytes:
    if not value:
        return b""
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("body_b64 is not valid base64") from exc


def _service_auth(
    request: Request, settings: EgressGatewaySettings
) -> JSONResponse | None:
    """Optional HMAC service token for the internal decision API.

    Empty token keeps development mode; production sets
    ``TIDAL_EGRESS_SERVICE_TOKEN`` so unauthenticated callers cannot drive DNS
    resolution or pollute the audit chain.
    """

    expected = settings.egress_service_token
    if not expected:
        return None
    header = request.headers.get("authorization", "")
    provided = ""
    if header.lower().startswith("bearer "):
        provided = header[len("bearer ") :].strip()
    if not provided or not hmac.compare_digest(
        provided.encode(), expected.encode()
    ):
        return JSONResponse(
            status_code=401,
            content=_error("UNAUTHORIZED", "invalid service token"),
        )
    return None


def _default_sink(settings: EgressGatewaySettings):
    if settings.egress_audit_path:
        return JsonlEgressAuditSink(settings.egress_audit_path)
    return MemoryEgressAuditSink()


def create_app(
    settings: EgressGatewaySettings | None = None,
    *,
    engine: EgressPolicyEngine | None = None,
    ready: bool = True,
    startup_resolver: DnsResolver | None = None,
) -> FastAPI:
    settings = settings or EgressGatewaySettings()
    engine = engine or EgressPolicyEngine(
        settings, audit_sink=_default_sink(settings)
    )
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if settings.egress_startup_check:
            report = await run_startup_checks(settings, resolver=startup_resolver)
            application.state.startup_report = report
            enforce_startup(report)
        if settings.egress_proxy_enabled:
            application.state.proxy_server = await start_proxy_server(engine, settings)
        try:
            yield
        finally:
            server = application.state.proxy_server
            if server is not None:
                server.close()
                await server.wait_closed()
                application.state.proxy_server = None

    app = FastAPI(
        title="tidal-egress-gateway", version="0.1.0", lifespan=lifespan
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.ready = ready
    app.state.startup_report = None
    app.state.proxy_server = None

    @app.exception_handler(RequestValidationError)
    async def _validation(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error("VALIDATION_ERROR", "request validation failed"),
        )

    @app.middleware("http")
    async def _cap_check_body(request: Request, call_next):  # noqa: ANN001
        if request.url.path == "/internal/v1/egress/check":
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    length = int(declared)
                except ValueError:
                    return JSONResponse(
                        status_code=400,
                        content=_error("VALIDATION_ERROR", "invalid Content-Length"),
                    )
                if length > settings.egress_check_max_body_bytes:
                    return JSONResponse(
                        status_code=413,
                        content=_error("REQUEST_TOO_LARGE", "request body too large"),
                    )
        return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(_request: Request) -> JSONResponse:
        if not ready or not engine.audit_ready:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "mode": settings.sovereignty_profile},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "mode": settings.sovereignty_profile},
        )

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(
            engine.metrics.render(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.post("/internal/v1/egress/check")
    async def check(body: EgressCheckBody, request: Request) -> JSONResponse:
        denied = _service_auth(request, settings)
        if denied is not None:
            return denied
        raw_body = await request.body()
        if len(raw_body) > settings.egress_check_max_body_bytes:
            return JSONResponse(
                status_code=413,
                content=_error("REQUEST_TOO_LARGE", "request body too large"),
            )
        try:
            payload = _decode_body(body.body_b64)
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content=_error("VALIDATION_ERROR", str(exc)),
            )
        decision = await engine.decide(
            EgressRequest(
                uid=body.uid,
                tenant_id=body.tenant_id,
                task_id=body.task_id,
                method=body.method,
                url=body.url,
                sni=body.sni,
                body=payload,
                data_level=body.data_level,
            )
        )
        data = decision.model_dump(mode="json")
        if decision.allowed:
            return JSONResponse(status_code=200, content=_ok(data))
        return JSONResponse(
            status_code=403,
            content=_error(
                "egress_denied",
                decision.reason,
                {"layer": decision.layer, "reason": decision.reason},
            ),
        )

    return app