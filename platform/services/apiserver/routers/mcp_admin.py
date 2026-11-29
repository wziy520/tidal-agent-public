"""MCP registry management API (platform-admin only, spec 03 §2.2)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok, paginated_response
from services.mcpgateway.schemas import McpServerCreate, McpServerPatch, ToolState
from tidal.errors import UpstreamError, ValidationError

router = APIRouter(prefix="/mcp/servers", tags=["mcp-admin"])

_ADMIN_ONLY = require_roles("platform-admin")


class ToolUidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_uid: str = Field(min_length=1, max_length=128)


def get_mcp_admin(request: Request) -> Any:
    admin = getattr(request.app.state, "mcp_admin", None)
    if admin is None:
        raise UpstreamError("MCP registry management is not configured")
    return admin


def _if_match(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ValidationError("If-Match must be an integer version") from exc


@router.get("")
async def list_servers(
    admin: Annotated[Any, Depends(get_mcp_admin)],
    _principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    enabled: Annotated[bool | None, Query()] = None,
):
    servers, total = await admin.list(page=page, limit=limit, enabled=enabled)
    return paginated_response(servers, total, page, limit)


@router.post("", status_code=201)
async def create_server(
    payload: McpServerCreate,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
):
    server = await admin.create(payload, actor=principal.uid)
    return json_response(ok(server), status_code=201)


@router.get("/{name}")
async def get_server(
    name: str,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    _principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
):
    return ok(await admin.get(name))


@router.patch("/{name}")
async def patch_server(
    name: str,
    payload: McpServerPatch,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    server = await admin.patch(
        name,
        payload.model_dump(exclude_unset=True),
        if_match=_if_match(if_match),
        actor=principal.uid,
    )
    return ok(server)


@router.delete("/{name}")
async def delete_server(
    name: str,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
):
    return ok(await admin.delete(name, actor=principal.uid))


@router.post("/{name}/discover")
async def discover_tools(
    name: str,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    _principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
):
    return ok(await admin.discover(name))


@router.get("/{name}/tools")
async def list_tools(
    name: str,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    _principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
    state: Annotated[ToolState | None, Query()] = None,
):
    return ok(await admin.tools(name, state))


@router.post("/{name}/tools/{tool_name}/approve")
async def approve_tool(
    name: str,
    tool_name: str,
    payload: ToolUidRequest,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
):
    version = await admin.approve(
        name, tool_name, payload.tool_uid, actor=principal.uid
    )
    return ok(version)


@router.post("/{name}/tools/{tool_name}/revoke")
async def revoke_tool(
    name: str,
    tool_name: str,
    admin: Annotated[Any, Depends(get_mcp_admin)],
    principal: Annotated[Principal, Depends(_ADMIN_ONLY)],
    payload: ToolUidRequest | None = None,
):
    tool_uid = payload.tool_uid if payload else None
    version = await admin.revoke(name, tool_name, tool_uid, actor=principal.uid)
    return ok(version)