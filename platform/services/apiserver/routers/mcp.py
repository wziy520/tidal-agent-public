"""Platform MCP Server: JSON-RPC 2.0 over streamable HTTP (US-022)."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from jsonschema import Draft202012Validator
from pydantic import ValidationError as PydanticValidationError

from services.apiserver.auth.deps import get_mcp_user
from services.apiserver.auth.jwt import (
    WS_SCOPE_READ,
    WS_SCOPE_WRITE,
    Principal,
)
from services.apiserver.mcp_tools import (
    LEGACY_READ_TOOLS,
    LEGACY_WRITE_TOOLS,
    TOOL_DEFINITIONS,
    TOOL_INPUT_SCHEMAS,
    TOOL_SCOPES,
    WRITE_TOOLS,
    McpContext,
    ToolError,
    dispatch_tool,
)
from services.apiserver.services.canonical import sha256_hex
from services.apiserver.settings import APISettings
from tidal.errors import (
    Conflict,
    ForbiddenError,
    InvalidTransition,
    NotFound,
    QuotaExceeded,
    TidalError,
    ValidationError,
)

logger = structlog.get_logger("tidal.apiserver.mcp")
SUPPORTED_VERSIONS = ("2026-07-28", "2025-06-18")
DEFAULT_VERSION = SUPPORTED_VERSIONS[0]

router = APIRouter(tags=["mcp"])


def _rpc_error(
    request_id: Any, code: int, message: str, data: dict[str, Any] | None = None
) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse(
        status_code=200,
        content=jsonable_encoder(
            {"jsonrpc": "2.0", "id": request_id, "error": error}
        ),
        headers={"Cache-Control": "no-store"},
    )


def _result(request_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content=jsonable_encoder({"jsonrpc": "2.0", "id": request_id, "result": result}),
        headers={"Cache-Control": "no-store"},
    )


def _tool_ok(structured: dict[str, Any]) -> dict[str, Any]:
    encoded = jsonable_encoder(structured)
    return {
        "content": [{"type": "text", "text": json.dumps(encoded, ensure_ascii=False)}],
        "structuredContent": encoded,
        "isError": False,
    }


def _tool_error(
    code: str,
    message: str,
    *,
    retry_after_ms: int | None = None,
    trace_id: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    structured: dict[str, Any] = {
        "code": code,
        "message": message,
        "retry_after_ms": retry_after_ms,
        "trace_id": trace_id,
    }
    if extra:
        structured.update(extra)
    encoded = jsonable_encoder(structured)
    return {
        "content": [{"type": "text", "text": json.dumps(encoded, ensure_ascii=False)}],
        "structuredContent": encoded,
        "isError": True,
    }


def _map_exception(exc: Exception, trace_id: str) -> dict[str, Any]:
    if isinstance(exc, ToolError):
        return _tool_error(
            exc.code,
            exc.message,
            retry_after_ms=exc.retry_after_ms,
            trace_id=trace_id,
            extra=exc.extra,
        )
    if isinstance(exc, QuotaExceeded):
        if exc.code == "rate_limited":
            code = "RATE_LIMITED"
        elif exc.code == "queue_backpressure":
            code = "QUEUE_BACKPRESSURE"
        else:
            code = "QUOTA_EXCEEDED"
        return _tool_error(code, exc.message or code, trace_id=trace_id)
    if isinstance(exc, InvalidTransition):
        return _tool_error("TASK_TERMINAL", "task is in a terminal state", trace_id=trace_id)
    if isinstance(exc, NotFound):
        return _tool_error("TASK_NOT_FOUND", "task not found", trace_id=trace_id)
    if isinstance(exc, ForbiddenError):
        return _tool_error("FORBIDDEN", exc.message or "forbidden", trace_id=trace_id)
    if isinstance(exc, (ValidationError, Conflict)):
        return _tool_error(
            "INVALID_ARGUMENT", exc.message or "invalid argument", trace_id=trace_id
        )
    if isinstance(exc, PydanticValidationError):
        return _tool_error("INVALID_ARGUMENT", "invalid tool arguments", trace_id=trace_id)
    logger.exception("mcp_tool_failure")
    return _tool_error("INTERNAL", "internal error", trace_id=trace_id)


async def _audit_tool(
    request: Request,
    principal: Principal,
    tool: str,
    arguments: dict[str, Any],
    result_code: str,
) -> None:
    try:
        await request.app.state.audit_service.append(
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action="tool.invoked",
            resource_type="tool",
            resource_id=tool,
            payload={
                "tool": tool,
                "params_hash": sha256_hex(arguments),
                "result_code": result_code,
            },
            request_id=request.state.request_id,
        )
    except Exception as exc:  # noqa: BLE001 - audit must not break tool calls
        logger.error("mcp_audit_failed", tool=tool, error=str(exc))


async def _rate_limited(request: Request, principal: Principal) -> int | None:
    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    second = int(repos.clock().timestamp())
    try:
        count = await repos.cache.incr_window(f"rl:mcp:{principal.uid}:{second}", 2)
    except TidalError:
        return None
    if count > settings.mcp_rate_limit_rps:
        return 1000
    return None


async def _approval_required(
    request: Request, principal: Principal, arguments: dict[str, Any]
) -> dict[str, Any] | None:
    settings: APISettings = request.app.state.settings
    repos = request.app.state.repos
    now = repos.clock()
    minute = int(now.timestamp() // 60)
    try:
        per_minute = await repos.cache.incr_window(
            f"rl:mcp:submit:{principal.uid}:{minute}", 70
        )
        session = await repos.cache.incr_window(
            f"rl:mcp:submit:session:{principal.uid}", 3600
        )
    except TidalError:
        return None
    if per_minute <= settings.mcp_submit_per_min and session <= settings.mcp_session_submit_cap:
        return None
    est_cpu = float(arguments.get("est_cpu", 2.0))
    est_duration = int(arguments.get("est_duration_s", 1800))
    return {
        "code": "APPROVAL_REQUIRED",
        "message": "submit confirmation is required; retry after the cooldown",
        "retry_after_ms": 60_000,
        "budget": {
            "est_cpu_hours": est_cpu * est_duration / 3600.0,
            "est_tokens": 0,
        },
    }


def _check_scope(principal: Principal, tool: str) -> dict[str, Any] | None:
    if principal.is_pat:
        required = TOOL_SCOPES.get(tool)
        if required is None or not principal.has_scope(required):
            return _tool_error(
                "FORBIDDEN",
                f"personal access token is missing the {required!r} scope",
            )
    else:
        if tool in LEGACY_READ_TOOLS and not principal.has_scope(WS_SCOPE_READ):
            return _tool_error("FORBIDDEN", "missing tidal.tasks:read scope")
        if tool in LEGACY_WRITE_TOOLS and not principal.has_scope(WS_SCOPE_WRITE):
            return _tool_error("FORBIDDEN", "missing tidal.tasks:write scope")
    # Role limits apply to every credential kind: a read-only auditor must not
    # regain write tools by minting a PAT with `tasks:write` (RBAC bypass).
    if tool in WRITE_TOOLS and principal.role == "auditor":
        return _tool_error("FORBIDDEN", "auditors have read-only tool access")
    return None


async def _guard_tool_call(
    request: Request,
    principal: Principal,
    name: str,
    arguments: dict[str, Any],
    rpc_id: Any,
) -> JSONResponse | None:
    schema = TOOL_INPUT_SCHEMAS.get(name)
    if schema is None:
        await _audit_tool(request, principal, name, arguments, "UNKNOWN_TOOL")
        return _rpc_error(rpc_id, -32602, f"Unknown tool: {name}")
    failure = next(iter(Draft202012Validator(schema).iter_errors(arguments)), None)
    if failure is not None:
        await _audit_tool(request, principal, name, arguments, "INVALID_ARGUMENT")
        return _rpc_error(rpc_id, -32602, failure.message, {"reason": failure.message})
    scope_error = _check_scope(principal, name)
    if scope_error is not None:
        await _audit_tool(request, principal, name, arguments, "FORBIDDEN")
        return _result(rpc_id, scope_error)
    retry_after = await _rate_limited(request, principal)
    if retry_after is not None:
        await _audit_tool(request, principal, name, arguments, "RATE_LIMITED")
        return _rpc_error(
            rpc_id,
            -32000,
            "RATE_LIMITED",
            {"code": "RATE_LIMITED", "retry_after_ms": retry_after},
        )
    if name != "tidal_submit_task":
        return None
    approval = await _approval_required(request, principal, arguments)
    if approval is None:
        return None
    await _audit_tool(request, principal, name, arguments, "APPROVAL_REQUIRED")
    return _result(
        rpc_id,
        _tool_error(
            approval["code"],
            approval["message"],
            retry_after_ms=approval["retry_after_ms"],
            trace_id=request.state.request_id,
            extra={"budget": approval["budget"]},
        ),
    )


async def _dispatch_and_reply(
    request: Request,
    principal: Principal,
    name: str,
    arguments: dict[str, Any],
    rpc_id: Any,
) -> JSONResponse:
    services = request.app.state
    request_id = request.state.request_id
    tenant = await services.repos.tenants.get(principal.tenant_id)
    context = McpContext(
        principal=principal,
        task_service=services.task_service,
        status_service=services.status_service,
        quota=services.quota_service,
        settings=services.settings,
        request_id=request_id,
        clock=services.repos.clock,
        config_service=getattr(services, "mcp_config_service", None),
        credential_service=getattr(services, "credential_service", None),
        pat_service=getattr(services, "pat_service", None),
        tenant=tenant,
        submission_guard=getattr(services, "submission_guard", None),
    )
    try:
        async with asyncio.timeout(services.settings.mcp_tool_timeout_s):
            structured = await dispatch_tool(name, arguments, context)
    except TimeoutError:
        await _audit_tool(request, principal, name, arguments, "INTERNAL")
        return _result(
            rpc_id,
            _tool_error(
                "INTERNAL", "tool call timed out", retry_after_ms=1000, trace_id=request_id
            ),
        )
    except Exception as exc:  # noqa: BLE001 - mapped to tool-level errors
        error = _map_exception(exc, request_id)
        code = error["structuredContent"]["code"]
        await _audit_tool(request, principal, name, arguments, code)
        return _result(rpc_id, error)
    await _audit_tool(request, principal, name, arguments, "OK")
    return _result(rpc_id, _tool_ok(structured))


async def _handle_tools_call(
    request: Request, principal: Principal, params: dict[str, Any]
) -> JSONResponse:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    rpc_id = params.get("id")
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return _rpc_error(rpc_id, -32602, "Invalid params")
    guard = await _guard_tool_call(request, principal, name, arguments, rpc_id)
    if guard is not None:
        return guard
    return await _dispatch_and_reply(request, principal, name, arguments, rpc_id)


@router.get("")
async def mcp_get() -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("")
async def mcp_post(
    request: Request,
    principal: Annotated[Principal, Depends(get_mcp_user)],
) -> Response:
    try:
        payload = await request.json()
    except ValueError:
        return _rpc_error(None, -32700, "Parse error")
    if not isinstance(payload, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    request_id = payload.get("id")
    method = payload.get("method")
    if payload.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _rpc_error(request_id, -32600, "Invalid Request")
    if not isinstance(request_id, (str, int)) and request_id is not None:
        return _rpc_error(None, -32600, "Invalid Request")
    if "id" not in payload:
        return Response(status_code=202)
    if method == "initialize":
        params = payload.get("params") or {}
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in SUPPORTED_VERSIONS else DEFAULT_VERSION
        return _result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "tidal-apiserver", "version": "0.1.0"},
            },
        )
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": TOOL_DEFINITIONS})
    if method == "tools/call":
        params = payload.get("params")
        if not isinstance(params, dict):
            return _rpc_error(request_id, -32602, "Invalid params")
        scoped_params = dict(params)
        scoped_params.setdefault("id", request_id)
        return await _handle_tools_call(request, principal, scoped_params)
    return _rpc_error(request_id, -32601, f"Method not found: {method}")