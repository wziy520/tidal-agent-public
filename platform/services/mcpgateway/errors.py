"""JSON-RPC 2.0 error codes plus gateway-specific domain errors."""

from __future__ import annotations

from typing import Any

from tidal.errors import TidalError

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
FORBIDDEN = -32001
RATE_LIMITED = -32002
TOOL_NOT_APPROVED = -32003
TOOL_SCHEMA_CHANGED = -32004
CREDENTIAL_UNAVAILABLE = -32005
UPSTREAM_UNAVAILABLE = -32006
RESULT_TOO_LARGE = -32007
BLOCKED_DESTINATION = -32008

MESSAGES = {
    PARSE_ERROR: "parse error",
    INVALID_REQUEST: "invalid request",
    METHOD_NOT_FOUND: "method not found",
    INVALID_PARAMS: "invalid params",
    INTERNAL_ERROR: "internal error",
    FORBIDDEN: "forbidden",
    RATE_LIMITED: "rate limited",
    TOOL_NOT_APPROVED: "tool not approved",
    TOOL_SCHEMA_CHANGED: "tool schema changed",
    CREDENTIAL_UNAVAILABLE: "credential unavailable",
    UPSTREAM_UNAVAILABLE: "upstream unavailable",
    RESULT_TOO_LARGE: "result too large",
    BLOCKED_DESTINATION: "blocked destination",
}


class JsonRpcError(Exception):
    def __init__(
        self,
        code: int,
        message: str | None = None,
        *,
        data: dict[str, Any] | None = None,
        http_status: int = 200,
    ) -> None:
        self.code = code
        self.message = message or MESSAGES.get(code, "error")
        self.data = data
        self.http_status = http_status
        super().__init__(self.message)

    def to_dict(self, request_id: str | int | None) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


class BlockedDestination(TidalError):
    code = "blocked_destination"
    http_status = 400


class CredentialUnavailable(TidalError):
    code = "credential_unavailable"
    http_status = 503


class AuditUnavailable(TidalError):
    code = "audit_unavailable"
    http_status = 503


def success(request_id: str | int | None, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}

def rate_limited_error(retry_after_ms: int) -> JsonRpcError:
    return JsonRpcError(
        RATE_LIMITED,
        "rate limited",
        data={"retry_after_ms": max(1, retry_after_ms), "code": "RATE_LIMITED"},
    )


def rate_limiter_unavailable() -> JsonRpcError:
    return JsonRpcError(
        INTERNAL_ERROR,
        "rate limiter unavailable",
        data={"code": "RATE_LIMITER_UNAVAILABLE", "retry_after_ms": 1000},
    )
