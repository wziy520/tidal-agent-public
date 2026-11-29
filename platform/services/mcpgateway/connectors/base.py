"""Shared JSON-RPC over streamable HTTP adapter runtime (Spec 08 §5).

Each built-in connector declares :class:`ToolSpec` objects (name, description,
input schema, level, handler).  The runtime publishes them with a stable
``tool_uid`` (so the gateway's pinning hash is reproducible), enforces
server-side credential injection, audits every call fail-closed, and never
forwards inbound sandbox headers to the upstream system.

Tools are plain coroutine functions receiving a frozen
:class:`ConnectorContext`; they return a JSON-serialisable payload.  Upstream
failures are returned as ``isError`` tool results with a structured code so the
gateway can classify them without leaking response bodies.
"""

from __future__ import annotations

import copy
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import jsonschema
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from services.mcpgateway.connectors.http import UpstreamFailure
from services.mcpgateway.errors import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    TOOL_SCHEMA_CHANGED,
    JsonRpcError,
)
from services.mcpgateway.hashing import args_hash, schema_hash, tool_uid

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-06-18")
MAX_REQUEST_BYTES = 1_048_576
MAX_RESULT_BYTES = 1_048_576
ToolLevel = Literal["L1", "L2", "L3"]
LOCAL_METHODS = frozenset({"ping", "initialize", "notifications/initialized"})
TOOL_METHODS = frozenset({"tools/list", "tools/call"})


class ConnectorError(Exception):
    """Business error returned to the caller as an ``isError`` tool result."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})
        super().__init__(message)

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            body["details"] = dict(self.details)
        return body


class AuditSink(Protocol):
    async def record(self, entry: Mapping[str, Any]) -> None: ...


class NullAuditSink:
    async def record(self, entry: Mapping[str, Any]) -> None:  # noqa: ARG002
        return None


class RecordingAuditSink:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    async def record(self, entry: Mapping[str, Any]) -> None:
        self.entries.append(dict(entry))


class CredentialProvider(Protocol):
    async def headers(self, *, server: str, tenant_id: str) -> dict[str, str]: ...


class StaticCredentialProvider:
    """Deterministic provider for development and tests."""

    def __init__(self, mapping: Mapping[tuple[str, str], Mapping[str, str]]) -> None:
        self._mapping = {
            (server, tenant): dict(headers)
            for (server, tenant), headers in mapping.items()
        }
        self.down = False

    async def headers(self, *, server: str, tenant_id: str) -> dict[str, str]:
        if self.down:
            raise ConnectorError(
                "CREDENTIAL_UNAVAILABLE", "credential backend unavailable", retryable=True
            )
        return dict(self._mapping.get((server, tenant_id), {}))


@dataclass(frozen=True)
class ConnectorContext:
    server_name: str
    tenant_id: str
    uid: str
    task_id: str
    credentials: Mapping[str, str]
    approval_token: str | None = None
    idempotency_key: str | None = None
    trace_id: str = ""
    now: datetime = field(default_factory=lambda: datetime.now(UTC))

    def upstream_headers(self) -> dict[str, str]:
        """Only server-side credential headers leave the adapter."""

        return dict(self.credentials)


ToolHandler = Callable[[ConnectorContext, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler = field(repr=False, compare=False)
    output_schema: dict[str, Any] | None = None
    level: ToolLevel = "L1"
    annotations: Mapping[str, Any] = field(default_factory=dict)

    def doc(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.output_schema is not None:
            doc["outputSchema"] = self.output_schema
        if self.annotations:
            doc["annotations"] = dict(self.annotations)
        return doc


class Connector:
    """One connector instance (server name + tool set + credentials + audit)."""

    def __init__(
        self,
        *,
        server_name: str,
        tools: tuple[ToolSpec, ...],
        credentials: CredentialProvider,
        audit: AuditSink | None = None,
        gateway_token: str = "",
        pinned_uids: Mapping[str, str] | None = None,
        max_result_bytes: int = MAX_RESULT_BYTES,
        clock: Callable[[], datetime] | None = None,
        resources: tuple[Any, ...] = (),
    ) -> None:
        if not server_name:
            raise ConnectorError("INVALID_CONFIG", "connector requires a server name")
        names = [tool.name for tool in tools]
        if len(names) != len(set(names)):
            raise ConnectorError("INVALID_CONFIG", "duplicate tool names")
        self._server_name = server_name
        self._provider = credentials
        self._audit = audit or NullAuditSink()
        self._gateway_token = gateway_token
        self._max_result_bytes = max_result_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        self._resources = tuple(resources)
        self._tools: dict[str, ToolSpec] = {}
        self._uids: dict[str, str] = {}
        self._idempotency: dict[str, tuple[str, dict[str, Any]]] = {}
        self._max_idempotency = 1000
        for tool in tools:
            self._tools[tool.name] = tool
            self._uids[tool.name] = tool_uid(
                server_name, tool.name, schema_hash(tool.doc())
            )
        self._pinned = dict(pinned_uids) if pinned_uids is not None else None

    @property
    def server_name(self) -> str:
        return self._server_name

    async def aclose(self) -> None:
        for resource in self._resources:
            close = getattr(resource, "aclose", None) or getattr(
                resource, "close", None
            )
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result

    def tool_uid(self, name: str) -> str:
        return self._uids[name]

    def tools_doc(self) -> list[dict[str, Any]]:
        documents: list[dict[str, Any]] = []
        for tool in self._tools.values():
            doc = tool.doc()
            doc["_meta"] = {
                "tidal": {
                    "tool_uid": self._uids[tool.name],
                    "schema_hash": schema_hash(doc),
                    "level": tool.level,
                    "read_only": tool.level == "L1",
                }
            }
            documents.append(doc)
        documents.sort(key=lambda item: item["name"])
        return documents

    def check_gateway_token(self, provided: str | None) -> None:
        if not self._gateway_token:
            return
        if not provided or not hmac.compare_digest(
            provided.encode(), self._gateway_token.encode()
        ):
            raise ConnectorError("FORBIDDEN", "invalid gateway token")

    def verify_pin(self, tool_name: str, provided_uid: str | None) -> None:
        expected = self._uids[tool_name]
        if self._pinned is not None:
            pinned = self._pinned.get(tool_name)
            if pinned != expected:
                raise ConnectorError(
                    "TOOL_SCHEMA_CHANGED",
                    f"tool {tool_name!r} is not the pinned version",
                )
        elif provided_uid is not None and not hmac.compare_digest(
            provided_uid, expected
        ):
            raise ConnectorError(
                "TOOL_SCHEMA_CHANGED", f"tool {tool_name!r} schema changed"
            )

    async def invoke(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        tenant_id: str,
        uid: str,
        task_id: str,
        approval_token: str | None,
        tool_uid_header: str | None,
    ) -> dict[str, Any]:
        tool = self._tools.get(tool_name)
        if tool is None:
            raise JsonRpcError(INVALID_PARAMS, f"unknown tool {tool_name!r}")
        _validate_arguments(tool, arguments)
        try:
            self.verify_pin(tool_name, tool_uid_header)
        except ConnectorError as exc:
            raise JsonRpcError(TOOL_SCHEMA_CHANGED, exc.message) from exc
        if tool.level in {"L2", "L3"} and not approval_token:
            return _tool_error(
                ConnectorError(
                    "APPROVAL_REQUIRED",
                    f"tool {tool_name!r} requires an approval token",
                )
            )
        idempotency_key = _idempotency_key(arguments)
        slot = (
            f"{tenant_id}|{tool_name}|{idempotency_key}"
            if idempotency_key
            else ""
        )
        ahash = args_hash(arguments)
        if slot:
            previous = self._idempotency.get(slot)
            if previous is not None:
                fingerprint, cached = previous
                if fingerprint != ahash:
                    return _tool_error(
                        ConnectorError(
                            "IDEMPOTENCY_CONFLICT",
                            "idempotency key reused with different arguments",
                        )
                    )
                return copy.deepcopy(cached)
        try:
            credentials = await self._provider.headers(
                server=self._server_name, tenant_id=tenant_id
            )
        except ConnectorError as exc:
            return _tool_error(exc)
        except Exception:  # noqa: BLE001 - credential backend failure
            return _tool_error(
                ConnectorError(
                    "CREDENTIAL_UNAVAILABLE",
                    "credential backend failed",
                    retryable=True,
                )
            )
        ctx = ConnectorContext(
            server_name=self._server_name,
            tenant_id=tenant_id,
            uid=uid,
            task_id=task_id,
            credentials=credentials,
            approval_token=approval_token,
            idempotency_key=_idempotency_key(arguments),
            trace_id=secrets.token_hex(8),
            now=self._clock(),
        )
        started = _audit_entry(ctx, tool, self._uids[tool_name], ahash, "started")
        try:
            await self._audit.record(started)
        except Exception:  # noqa: BLE001 - audit is fail-closed
            return _tool_error(
                ConnectorError(
                    "AUDIT_UNAVAILABLE", "audit backend unavailable", retryable=True
                )
            )
        try:
            payload = await tool.handler(ctx, arguments)
        except ConnectorError as exc:
            await self._safe_audit(
                _audit_entry(ctx, tool, self._uids[tool_name], ahash, "error", exc.code)
            )
            return _tool_error(exc)
        except UpstreamFailure as exc:
            await self._safe_audit(
                _audit_entry(ctx, tool, self._uids[tool_name], ahash, "error", exc.code)
            )
            return _tool_error(
                ConnectorError(exc.code, exc.message, retryable=exc.retryable)
            )
        except Exception:  # noqa: BLE001 - never leak upstream internals
            await self._safe_audit(
                _audit_entry(
                    ctx, tool, self._uids[tool_name], ahash, "error", "INTERNAL"
                )
            )
            return _tool_error(
                ConnectorError("INTERNAL", "connector failed", retryable=True)
            )
        result = _tool_result(payload)
        encoded = json.dumps(result, ensure_ascii=False, default=str).encode()
        if len(encoded) > self._max_result_bytes:
            result = _truncate_result(result, self._max_result_bytes)
            encoded = json.dumps(result, ensure_ascii=False, default=str).encode()
        await self._safe_audit(
            _audit_entry(
                ctx,
                tool,
                self._uids[tool_name],
                ahash,
                "allowed",
                result_bytes=len(encoded),
            )
        )
        if slot:
            self._idempotency[slot] = (ahash, copy.deepcopy(result))
            while len(self._idempotency) > self._max_idempotency:
                self._idempotency.pop(next(iter(self._idempotency)))
        return result

    async def _safe_audit(self, entry: dict[str, Any]) -> None:
        try:
            await self._audit.record(entry)
        except Exception:  # noqa: BLE001 - the call already happened
            return None


def _audit_entry(
    ctx: ConnectorContext,
    tool: ToolSpec,
    uid: str,
    ahash: str,
    decision: str,
    error_code: str = "",
    *,
    result_bytes: int = 0,
) -> dict[str, Any]:
    return {
        "trace_id": ctx.trace_id,
        "tenant_id": ctx.tenant_id,
        "user_id": ctx.uid,
        "task_id": ctx.task_id,
        "server_name": ctx.server_name,
        "tool_name": tool.name,
        "tool_uid": uid,
        "args_hash": ahash,
        "decision": decision,
        "error_code": error_code,
        "result_bytes": result_bytes,
        "ts": ctx.now.isoformat(),
    }


def _validate_arguments(tool: ToolSpec, arguments: Any) -> None:
    if not isinstance(arguments, dict):
        raise JsonRpcError(INVALID_PARAMS, "tool arguments must be an object")
    try:
        jsonschema.Draft202012Validator(tool.input_schema).validate(arguments)
    except jsonschema.ValidationError as exc:
        path = ".".join(str(part) for part in exc.absolute_path) or "<root>"
        raise JsonRpcError(
            INVALID_PARAMS, f"invalid arguments at {path}: {exc.message}"
        ) from exc


def _idempotency_key(arguments: Mapping[str, Any]) -> str | None:
    value = arguments.get("idempotency_key")
    return value if isinstance(value, str) and value else None


def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": False,
    }


def _tool_error(error: ConnectorError) -> dict[str, Any]:
    body = {"error": error.payload()}
    return {
        "content": [{"type": "text", "text": json.dumps(body, sort_keys=True)}],
        "structuredContent": body,
        "isError": True,
    }


def _truncate_result(result: dict[str, Any], limit: int) -> dict[str, Any]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        structured = dict(structured)
        structured["truncated"] = True
        result = {
            **result,
            "structuredContent": structured,
            "content": [{"type": "text", "text": json.dumps(structured, sort_keys=True, default=str)[: max(1, limit // 2)]}],
        }
    return result


def _parse_rpc(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise JsonRpcError(PARSE_ERROR) from exc
    if isinstance(data, list):
        raise JsonRpcError(INVALID_REQUEST, "batch requests are not supported")
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        raise JsonRpcError(INVALID_REQUEST)
    method = data.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcError(INVALID_REQUEST)
    params = data.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_REQUEST)
    request_id = data.get("id")
    if "id" in data and not isinstance(request_id, (str, int)) and request_id is not None:
        raise JsonRpcError(INVALID_REQUEST)
    return {
        "id": request_id,
        "method": method,
        "params": params,
        "notification": "id" not in data,
    }


def _success(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, exc: JsonRpcError) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": exc.code, "message": exc.message}}


def create_connector_app(
    connector: Connector,
    *,
    path_prefix: str = "/mcp",
    max_request_bytes: int = MAX_REQUEST_BYTES,
) -> FastAPI:
    """Expose one connector as a stateless MCP streamable-HTTP endpoint."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # noqa: ANN202, ARG001
        yield
        await connector.aclose()

    app = FastAPI(
        title=f"tidal-mcp-{connector.server_name}",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.post(f"{path_prefix}/{{server_name}}")
    async def rpc_endpoint(server_name: str, request: Request) -> JSONResponse:
        if server_name != connector.server_name:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "SERVER_NOT_FOUND", "message": "unknown server"}},
            )
        try:
            connector.check_gateway_token(request.headers.get("x-tidal-gateway-token"))
        except ConnectorError:
            return JSONResponse(
                status_code=401,
                content={"error": {"code": "FORBIDDEN", "message": "invalid gateway token"}},
            )
        content_type = request.headers.get("content-type", "")
        if "application/json" not in content_type:
            return JSONResponse(status_code=406, content={"error": {"code": "NOT_ACCEPTABLE"}})
        accept = request.headers.get("accept", "")
        if accept and not (
            "application/json" in accept or "text/event-stream" in accept
        ):
            return JSONResponse(status_code=406, content={"error": {"code": "NOT_ACCEPTABLE"}})
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > max_request_bytes:
                    return JSONResponse(status_code=413, content={"error": {"code": "TOO_LARGE"}})
            except ValueError:
                return JSONResponse(status_code=400, content={"error": {"code": "INVALID_REQUEST"}})
        raw = await request.body()
        if len(raw) > max_request_bytes:
            return JSONResponse(status_code=413, content={"error": {"code": "TOO_LARGE"}})
        try:
            parsed = _parse_rpc(raw)
        except JsonRpcError as exc:
            return JSONResponse(content=_error(None, exc))
        method = parsed["method"]
        request_id = parsed["id"]
        header_method = request.headers.get("mcp-method")
        header_name = request.headers.get("mcp-name")
        if header_method is not None and header_method != method:
            return JSONResponse(content=_error(request_id, JsonRpcError(INVALID_REQUEST, "Mcp-Method mismatch")))
        if method in TOOL_METHODS and header_method is None:
            return JSONResponse(content=_error(request_id, JsonRpcError(INVALID_REQUEST, "Mcp-Method is required")))
        if method == "tools/call":
            tool_name = parsed["params"].get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return JSONResponse(content=_error(request_id, JsonRpcError(INVALID_PARAMS, "tool name is required")))
            if header_name is not None and header_name != tool_name:
                return JSONResponse(content=_error(request_id, JsonRpcError(INVALID_REQUEST, "Mcp-Name mismatch")))
        if method == "ping":
            return JSONResponse(content=_success(request_id, {}))
        if method == "notifications/initialized":
            return JSONResponse(status_code=202, content=None)
        if method == "initialize":
            requested = parsed["params"].get("protocolVersion")
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return JSONResponse(
                content=_success(
                    request_id,
                    {
                        "protocolVersion": version,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": connector.server_name, "version": "0.1.0"},
                    },
                )
            )
        if method == "tools/list":
            return JSONResponse(content=_success(request_id, {"tools": connector.tools_doc()}))
        if method != "tools/call":
            return JSONResponse(content=_error(request_id, JsonRpcError(METHOD_NOT_FOUND)))
        arguments = parsed["params"].get("arguments", {})
        try:
            result = await connector.invoke(
                tool_name,
                arguments,
                tenant_id=request.headers.get("x-tidal-tenant", ""),
                uid=request.headers.get("x-tidal-uid", ""),
                task_id=request.headers.get("x-tidal-task", ""),
                approval_token=request.headers.get("x-tidal-approval-token"),
                tool_uid_header=request.headers.get("mcp-tool-uid"),
            )
        except JsonRpcError as exc:
            return JSONResponse(content=_error(request_id, exc))
        return JSONResponse(content=_success(request_id, result))

    return app


__all__ = [
    "AuditSink",
    "Connector",
    "ConnectorContext",
    "ConnectorError",
    "CredentialProvider",
    "LOCAL_METHODS",
    "MAX_REQUEST_BYTES",
    "MAX_RESULT_BYTES",
    "NullAuditSink",
    "RecordingAuditSink",
    "StaticCredentialProvider",
    "TOOL_METHODS",
    "ToolLevel",
    "ToolSpec",
    "create_connector_app",
]