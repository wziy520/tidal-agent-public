"""User MCP connector self-service API (Spec 11 section 1).

Catalog browsing is open to every authenticated user; "my connectors" writes
are always bound to the caller's uid.  Tool discovery is served through the
mcp-gateway registry with ``tool_uid`` pinning, and the response marks which
tools the user has allowed.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.mcp_config_service import McpConfigService
from tidal.errors import UpstreamError
from tidal.selfservice import UserConnectorConfig

router = APIRouter(prefix="/mcp", tags=["mcp-selfservice"])

WRITE_ROLES = ("employee", "tenant-admin", "platform-admin")
READ_ROLES = WRITE_ROLES + ("auditor",)


class ConnectorConfigCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "connector_id": "A01",
                "credential_id": "6f2a...",
                "allowed_tools": ["list_repos", "get_file"],
                "defaults": {"ref": "main"},
            }
        },
    )

    connector_id: str = Field(min_length=1, max_length=64)
    credential_id: str | None = Field(default=None, max_length=128)
    allowed_tools: list[str] = Field(default_factory=list, max_length=50)
    defaults: dict[str, Any] = Field(default_factory=dict)


class ConnectorConfigUpdate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "credential_id": "6f2a...",
                "allowed_tools": ["list_repos"],
                "defaults": {"ref": "develop"},
            }
        },
    )

    credential_id: str | None = Field(default=None, max_length=128)
    allowed_tools: list[str] | None = Field(default=None, max_length=50)
    defaults: dict[str, Any] | None = None


def _service(request: Request) -> McpConfigService:
    service = getattr(request.app.state, "mcp_config_service", None)
    if service is None:
        raise UpstreamError("MCP self-service is not configured")
    return service


def _read(config: UserConnectorConfig) -> dict[str, Any]:
    return {
        "id": config.id,
        "owner_uid": config.owner_uid,
        "connector_id": config.connector_id,
        "credential_id": config.credential_id,
        "allowed_tools": list(config.allowed_tools),
        "defaults": dict(config.defaults),
        "created_at": config.created_at,
        "updated_at": config.updated_at or config.created_at,
    }


@router.get(
    "/catalog",
    summary="Browse the MCP connector catalog",
    description=(
        "Returns the 41 platform connectors with category, auth model, roles, "
        "data level, priority and tool list, plus whether a gateway server is "
        "registered for the connector."
    ),
)
async def list_catalog(
    request: Request,
    _principal: Annotated[Principal, Depends(get_current_user)],
    category: Annotated[str | None, Query(max_length=32)] = None,
    priority: Annotated[str | None, Query(pattern="^P[0-2]$")] = None,
):
    data = await _service(request).catalog(category=category, priority=priority)
    envelope = ok(data["connectors"])
    envelope["meta"] = {
        "total": data["total"],
        "page": 1,
        "limit": data["total"],
        "registered_servers": data["registered_servers"],
    }
    return json_response(envelope)


@router.get(
    "/my-connectors",
    summary="List my MCP connector configurations",
    description="Lists only the caller's own connector bindings.",
)
async def list_my_connectors(
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
):
    configs = await _service(request).list(principal=principal)
    return json_response(ok([_read(config) for config in configs]))


@router.post(
    "/my-connectors",
    status_code=201,
    summary="Configure one of my MCP connectors",
    description=(
        "Binds a catalog connector to the caller's own vault credential and "
        "an explicit tool allowlist. One configuration per connector."
    ),
)
async def create_my_connector(
    payload: ConnectorConfigCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    config = await _service(request).create(
        principal=principal,
        connector_id=payload.connector_id,
        credential_id=payload.credential_id,
        allowed_tools=payload.allowed_tools,
        defaults=payload.defaults,
        request_id=request.state.request_id,
    )
    return json_response(ok(_read(config)), status_code=201)


@router.get(
    "/my-connectors/{config_id}",
    summary="Get one of my connector configurations",
    description="Returns 403 when the configuration belongs to another user.",
)
async def get_my_connector(
    config_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
):
    config = await _service(request).get(principal=principal, config_id=config_id)
    return json_response(ok(_read(config)))


@router.put(
    "/my-connectors/{config_id}",
    summary="Update one of my connector configurations",
    description="Replaces credential, allowed tools and defaults; connector_id is immutable.",
)
async def update_my_connector(
    config_id: str,
    payload: ConnectorConfigUpdate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    config = await _service(request).update(
        principal=principal,
        config_id=config_id,
        credential_id=payload.credential_id,
        allowed_tools=payload.allowed_tools,
        defaults=payload.defaults,
        request_id=request.state.request_id,
    )
    return json_response(ok(_read(config)))


@router.delete(
    "/my-connectors/{config_id}",
    summary="Delete one of my connector configurations",
    description="Deletes the binding; the vault credential is not revoked.",
)
async def delete_my_connector(
    config_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    config = await _service(request).delete(
        principal=principal,
        config_id=config_id,
        request_id=request.state.request_id,
    )
    return json_response(ok({"id": config.id, "deleted": True}))


@router.get(
    "/my-connectors/{config_id}/tools",
    summary="Discover tools for one of my connectors",
    description=(
        "Calls the mcp-gateway tools/list path and returns pinned "
        "``tool_uid``/``schema_hash`` values for the configured connector. "
        "Each tool is marked allowed/denied by the user's tool allowlist."
    ),
)
async def list_my_connector_tools(
    config_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
):
    data = await _service(request).tools(principal=principal, config_id=config_id)
    return json_response(ok(data))


__all__ = [
    "ConnectorConfigCreate",
    "ConnectorConfigUpdate",
    "router",
]