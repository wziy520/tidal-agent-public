"""MCP registry management facade shared by apiserver and mcp-gateway.

The gateway owns the registry/pinning domain logic; the apiserver exposes the
management API.  This facade adapts the two so the router depends on a small,
stable surface instead of reaching into gateway internals.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from services.mcpgateway.pinning import PinningService
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.schemas import (
    McpServer,
    McpServerCreate,
    ToolState,
    ToolVersion,
)
from tidal.errors import UpstreamError

ToolListFn = Callable[[McpServer], Awaitable[list[dict[str, Any]]]]


class McpAdminService:
    def __init__(
        self,
        registry: RegistryService,
        pinning: PinningService,
        tool_versions: Any,
        *,
        list_tools: ToolListFn | None = None,
    ) -> None:
        self._registry = registry
        self._pinning = pinning
        self._versions = tool_versions
        self._list_tools = list_tools

    async def create(self, payload: McpServerCreate, *, actor: str) -> dict[str, Any]:
        return await self._registry.create(payload, actor=actor)

    async def get(self, name: str) -> dict[str, Any]:
        return await self._registry.get(name)

    async def list(
        self, *, page: int, limit: int, enabled: bool | None
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._registry.list(page=page, limit=limit, enabled=enabled)

    async def patch(
        self,
        name: str,
        changes: dict[str, Any],
        *,
        if_match: int | None,
        actor: str,
    ) -> dict[str, Any]:
        return await self._registry.patch(
            name, changes, if_match=if_match, actor=actor
        )

    async def delete(self, name: str, *, actor: str) -> dict[str, Any]:
        await self._registry.delete(name, actor=actor)
        return await self._registry.get(name)

    async def discover(self, name: str) -> dict[str, Any]:
        if self._list_tools is None:
            raise UpstreamError("tool discovery is not configured")
        server = await self._registry.server_record(name)
        tools = await self._list_tools(server)
        result = await self._pinning.discover(server, tools)
        return {
            "versions": [_version_view(version) for version in result.versions],
            "pending": list(result.pending),
            "frozen": list(result.frozen),
        }

    async def tools(
        self, name: str, state: ToolState | None = None
    ) -> list[dict[str, Any]]:
        await self._registry.server_record(name)
        versions = await self._versions.list(name, state)
        return [_version_view(version) for version in versions]

    async def approve(
        self, name: str, tool_name: str, tool_uid: str, *, actor: str
    ) -> dict[str, Any]:
        server = await self._registry.server_record(name)
        version = await self._pinning.approve(
            server, tool_name, tool_uid, approved_by=actor
        )
        return _version_view(version)

    async def revoke(
        self, name: str, tool_name: str, tool_uid: str | None, *, actor: str
    ) -> dict[str, Any]:
        server = await self._registry.server_record(name)
        version = await self._pinning.revoke(
            server, tool_name, tool_uid, actor=actor
        )
        return _version_view(version)


def _version_view(version: ToolVersion) -> dict[str, Any]:
    return version.model_dump(mode="json")