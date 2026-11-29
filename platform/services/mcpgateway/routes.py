"""HTTP routes for the inbound MCP gateway."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from services.mcpgateway.auth import require_tenant_header, verify_with_settings
from services.mcpgateway.config import McpGatewaySettings
from services.mcpgateway.errors import FORBIDDEN, INVALID_REQUEST, JsonRpcError
from services.mcpgateway.outcomes import GatewayOutcome
from services.mcpgateway.schemas import RpcRequest, parse_rpc_request
from services.mcpgateway.service import McpGatewayService
from tidal.errors import AuthError, TidalError


def install_routes(app: FastAPI) -> None:
    app.add_api_route("/healthz", healthz, methods=["GET"])
    app.add_api_route("/readyz", readyz, methods=["GET"])
    app.add_api_route("/metrics", metrics_endpoint, methods=["GET"])
    app.add_api_route("/mcp/{server_name}", mcp_get, methods=["GET"])
    app.add_api_route("/mcp/{server_name}", mcp_post, methods=["POST"])


async def healthz() -> dict:
    return {"status": "ok"}


async def readyz() -> dict:
    return {"status": "ok"}


async def metrics_endpoint(request: Request) -> Response:
    sink = request.app.state.metrics
    body = sink.render() if hasattr(sink, "render") else b""
    return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")


async def mcp_get(server_name: str) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(
        {"error": {"code": INVALID_REQUEST, "message": "GET is not supported"}},
        status_code=405,
        headers={"Allow": "POST"},
    )


async def mcp_post(server_name: str, request: Request):
    settings: McpGatewaySettings = request.app.state.settings
    metrics = request.app.state.metrics
    try:
        principal = authenticate(request, settings)
    except TidalError as exc:
        metrics.auth_failure()
        return auth_failure(exc)

    rejection = _transport_error(request)
    if rejection is not None:
        return rejection
    try:
        raw = await _read_body_capped(request, settings.max_request_bytes)
    except _BodyTooLarge:
        metrics.request(server_name, "unknown", 413)
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": INVALID_REQUEST,
                    "message": "request body exceeds the gateway limit",
                },
            },
            status_code=413,
        )
    except JsonRpcError as exc:
        return JSONResponse(exc.to_dict(None))
    try:
        rpc = parse_rpc_request(raw)
        check_protocol_headers(request, rpc)
    except JsonRpcError as exc:
        return JSONResponse(exc.to_dict(None))

    service: McpGatewayService = request.app.state.service
    try:
        outcome = await service.handle(
            principal,
            server_name,
            rpc,
            approval_token=request.headers.get("x-tidal-approval-token"),
        )
    except JsonRpcError as exc:
        metrics.request(server_name, rpc.method, exc.http_status)
        return JSONResponse(exc.to_dict(rpc.request_id), status_code=exc.http_status)
    metrics.request(server_name, rpc.method, outcome.status)
    if rpc.notification:
        return Response(status_code=202)
    return _render(outcome)


def authenticate(request: Request, settings: McpGatewaySettings):
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise AuthError("missing bearer token", code="invalid_token")
    principal = verify_with_settings(header[len("bearer ") :].strip(), settings)
    require_tenant_header(principal, request.headers.get("x-tidal-tenant"))
    return principal


def auth_failure(exc: TidalError) -> JSONResponse:
    status = 401 if exc.http_status == 401 else 403
    headers = {"WWW-Authenticate": 'Bearer error="invalid_token"'} if status == 401 else {}
    return JSONResponse(
        {"error": {"code": FORBIDDEN, "message": exc.message or exc.code}},
        status_code=status,
        headers=headers,
    )


class _BodyTooLarge(Exception):
    """Request body exceeded the configured limit."""


def _declared_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise JsonRpcError(INVALID_REQUEST, "invalid Content-Length") from exc


async def _read_body_capped(request: Request, limit: int) -> bytes:
    """Read the body incrementally so oversized uploads never fill memory."""

    declared = _declared_length(request)
    if declared is not None and declared > limit:
        raise _BodyTooLarge()
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _transport_error(request: Request) -> JSONResponse | None:
    accept = request.headers.get("accept", "")
    if "application/json" not in accept and "text/event-stream" not in accept:
        return JSONResponse(
            {"error": {"code": INVALID_REQUEST, "message": "unsupported Accept"}},
            status_code=406,
        )
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" not in content_type:
        return JSONResponse(
            {"error": {"code": INVALID_REQUEST, "message": "content-type must be JSON"}},
            status_code=415,
        )
    return None


def check_protocol_headers(request: Request, rpc: RpcRequest) -> None:
    protocol = request.headers.get("mcp-protocol-version")
    method_header = request.headers.get("mcp-method")
    name_header = request.headers.get("mcp-name")
    if protocol == "2026-07-28":
        if not method_header:
            raise JsonRpcError(INVALID_REQUEST, "Mcp-Method header is required")
        if rpc.method == "tools/call" and not name_header:
            raise JsonRpcError(INVALID_REQUEST, "Mcp-Name header is required")
    if method_header is not None and method_header != rpc.method:
        raise JsonRpcError(INVALID_REQUEST, "Mcp-Method does not match the request body")
    if name_header is not None and name_header != rpc.params.get("name"):
        raise JsonRpcError(INVALID_REQUEST, "Mcp-Name does not match params.name")


def _render(outcome: GatewayOutcome) -> Response:
    if outcome.stream is not None:
        headers = {"cache-control": "no-cache", "x-accel-buffering": "no"}
        headers.update(outcome.headers)
        return StreamingResponse(
            outcome.stream, media_type="text/event-stream", headers=headers
        )
    return JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers)