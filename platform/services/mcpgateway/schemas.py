"""JSON-RPC envelopes, registry DTOs and frozen registry records."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.mcpgateway.errors import INVALID_REQUEST, PARSE_ERROR, JsonRpcError

SERVER_NAME_PATTERN = r"^[a-z][a-z0-9-]{1,62}$"
TOOL_NAME_PATTERN = r"^[A-Za-z0-9_.-]{1,128}$"
LEVELS = ("L0", "L1", "L2", "L3")
AUTH_TYPES = ("none", "api_key", "bearer", "oauth2_client_credentials", "oauth2_token_exchange")
TRANSPORTS = ("streamable_http",)

AuthType = Literal["none", "api_key", "bearer", "oauth2_client_credentials", "oauth2_token_exchange"]


@dataclass(frozen=True)
class RpcRequest:
    request_id: str | int | None
    method: str
    params: dict[str, Any]
    notification: bool


def parse_rpc_request(raw: bytes) -> RpcRequest:
    """Parse exactly one JSON-RPC 2.0 request; batch is rejected (spec 2.1)."""

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JsonRpcError(PARSE_ERROR, http_status=200) from exc
    if isinstance(data, list):
        raise JsonRpcError(INVALID_REQUEST, "batch requests are not supported")
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        raise JsonRpcError(INVALID_REQUEST)
    method = data.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcError(INVALID_REQUEST)
    params = data.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_REQUEST)
    request_id = data.get("id")
    if "id" in data and not isinstance(request_id, (str, int)) and request_id is not None:
        raise JsonRpcError(INVALID_REQUEST)
    return RpcRequest(
        request_id=request_id,
        method=method,
        params=params,
        notification="id" not in data,
    )


class ToolState(StrEnum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    BLOCKED = "BLOCKED"


class McpServer(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(pattern=SERVER_NAME_PATTERN)
    base_url: str
    transport: Literal["streamable_http"] = "streamable_http"
    auth_type: AuthType = "none"
    auth_ref: str | None = None
    tool_allowlist: dict[str, str] = Field(default_factory=dict)
    param_constraints: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    tool_hashes: dict[str, str] = Field(default_factory=dict)
    visible_tenants: tuple[str, ...] = ()
    enabled: bool = False
    timeout_s: int = Field(default=30, ge=1, le=120)
    max_result_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    version: int = Field(default=1, ge=1)
    created_by: str = ""
    created_at: datetime
    updated_at: datetime

    def visible_to(self, tenant_id: str) -> bool:
        return "*" in self.visible_tenants or tenant_id in self.visible_tenants


class McpServerCreate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=SERVER_NAME_PATTERN)
    base_url: str
    transport: Literal["streamable_http"] = "streamable_http"
    auth_type: AuthType = "none"
    auth_ref: str | None = None
    tool_allowlist: dict[str, str] = Field(default_factory=dict)
    param_constraints: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    visible_tenants: list[str] = Field(default_factory=list)
    enabled: bool = False
    timeout_s: int = Field(default=30, ge=1, le=120)
    max_result_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"}:
            raise ValueError("base_url must use http or https")
        if parts.username or parts.password:
            raise ValueError("base_url must not contain userinfo")
        if parts.fragment:
            raise ValueError("base_url must not contain a fragment")
        if not parts.hostname:
            raise ValueError("base_url must contain a host")
        return value

    @field_validator("tool_allowlist")
    @classmethod
    def _validate_allowlist(cls, value: dict[str, str]) -> dict[str, str]:
        for tool, level in value.items():
            if level not in LEVELS:
                raise ValueError(f"invalid tool level {level!r} for {tool!r}")
        return value


class McpServerPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str | None = None
    auth_type: AuthType | None = None
    auth_ref: str | None = None
    tool_allowlist: dict[str, str] | None = None
    param_constraints: dict[str, list[dict[str, Any]]] | None = None
    visible_tenants: list[str] | None = None
    enabled: bool | None = None
    timeout_s: int | None = Field(default=None, ge=1, le=120)
    max_result_bytes: int | None = Field(default=None, ge=1024, le=16_777_216)


class GrantUpsert(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1)
    enabled: bool = True
    tool_levels: dict[str, str] = Field(default_factory=dict)

    @field_validator("tool_levels")
    @classmethod
    def _validate_levels(cls, value: dict[str, str]) -> dict[str, str]:
        for tool, level in value.items():
            if level not in LEVELS:
                raise ValueError(f"invalid tool level {level!r} for {tool!r}")
        return value


class TenantGrant(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str
    server_name: str
    enabled: bool = True
    tool_levels: dict[str, str] = Field(default_factory=dict)
    created_by: str = ""
    created_at: datetime


class ToolVersion(BaseModel):
    model_config = ConfigDict(frozen=True)

    server_name: str
    tool_name: str = Field(pattern=TOOL_NAME_PATTERN)
    tool_uid: str
    schema_hash: str
    schema_doc: dict[str, Any]
    state: ToolState = ToolState.PENDING
    approved_by: str | None = None
    approved_at: datetime | None = None
    discovered_at: datetime


class EncryptedCredential(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str
    server_name: str
    ciphertext: bytes
    nonce: bytes
    key_version: int = 1
    updated_at: datetime


def server_view(server: McpServer) -> dict[str, Any]:
    """Serialise a server without ever exposing ``auth_ref``."""

    data = server.model_dump(mode="json")
    data.pop("auth_ref", None)
    data["auth_ref_set"] = bool(server.auth_ref)
    return data


def grant_view(grant: TenantGrant) -> dict[str, Any]:
    return grant.model_dump(mode="json")


def tool_result_doc(version: ToolVersion) -> dict[str, Any]:
    return dict(version.schema_doc)