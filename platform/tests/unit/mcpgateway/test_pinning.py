"""MCP-T04: discovery, tool_uid pinning and approval (RED first)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.mcpgateway.errors import (
    TOOL_NOT_APPROVED,
    UPSTREAM_UNAVAILABLE,
    JsonRpcError,
)
from services.mcpgateway.hashing import schema_hash, tool_uid
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.repo import MemoryServerRepo, MemoryToolVersionRepo
from services.mcpgateway.schemas import McpServer, ToolState
from tidal.errors import Conflict

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self.now += timedelta(seconds=seconds)


def _server(**overrides) -> McpServer:
    data = {
        "name": "github",
        "base_url": "https://git.example.com/mcp",
        "enabled": True,
        "visible_tenants": ("tenant-1",),
        "tool_allowlist": {"search": "L1", "create_issue": "L2"},
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return McpServer(**data)


def _tool(**overrides) -> dict:
    tool = {
        "name": "search",
        "description": "Search repositories",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
    }
    tool.update(overrides)
    return tool


def _service(clock=None, **overrides):
    servers = MemoryServerRepo()
    versions = MemoryToolVersionRepo()
    service = PinningService(
        servers,
        versions,
        clock=clock or Clock(),
        rediscover_s=300,
        rediscover_timeout_s=0.1,
        **overrides,
    )
    return service, servers, versions


@pytest.mark.asyncio
async def test_first_discovery_creates_pending_without_auto_approval():
    service, servers, versions = _service()
    server = _server()
    await servers.save(server)

    result = await service.discover(server, [_tool()])

    assert result.pending == ("search",)
    assert result.frozen == ()
    active = await versions.get_active("github", "search")
    assert active is None
    version = await versions.get("github", "search", tool_uid("github", "search", schema_hash(_tool())))
    assert version is not None
    assert version.state is ToolState.PENDING
    assert await service.active_tools("github") == []
    with pytest.raises(JsonRpcError) as exc:
        await service.verify_call(server, "search")
    assert exc.value.code == TOOL_NOT_APPROVED


@pytest.mark.asyncio
async def test_admin_approval_activates_and_records_snapshot():
    service, servers, versions = _service()
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    uid = tool_uid("github", "search", schema_hash(_tool()))

    version = await service.approve(
        server, "search", uid, approved_by="admin-1"
    )

    assert version.state is ToolState.ACTIVE
    assert version.approved_by == "admin-1"
    refreshed = await servers.get("github")
    assert refreshed.tool_hashes == {"search": uid}
    assert [v.tool_name for v in await service.active_tools("github")] == ["search"]
    assert await service.verify_call(refreshed, "search") == version


@pytest.mark.asyncio
async def test_repeat_discovery_does_not_duplicate_versions():
    service, servers, versions = _service()
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    await service.discover(server, [_tool()])
    assert len(await versions.list("github")) == 1


@pytest.mark.asyncio
async def test_approve_stale_uid_conflict():
    service, servers, versions = _service()
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    with pytest.raises(Conflict):
        await service.approve(server, "search", "0" * 64, approved_by="admin-1")


@pytest.mark.asyncio
async def test_auto_approve_discovery_option():
    clock = Clock()
    service, servers, versions = _service(clock, auto_approve=True)
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])

    active = await versions.get_active("github", "search")
    assert active is not None
    assert active.state is ToolState.ACTIVE
    assert (await servers.get("github")).tool_hashes


@pytest.mark.asyncio
async def test_invalid_tool_definitions_are_skipped():
    service, servers, versions = _service()
    await servers.save(_server())
    server = await servers.get("github")
    result = await service.discover(
        server,
        [
            _tool(name="bad name!"),
            _tool(name="huge", description="x" * 9000),
            _tool(name="too-big", inputSchema={"blob": "y" * 70000}),
            _tool(name="ok"),
        ],
    )
    assert result.pending == ("ok",)
    assert len(await versions.list("github")) == 1


@pytest.mark.asyncio
async def test_ensure_fresh_uses_cache_within_rediscover_window():
    clock = Clock()
    service, servers, versions = _service(clock, auto_approve=True)
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])

    async def must_not_call(_server):  # noqa: ARG001
        raise AssertionError("rediscovery should not happen")

    active = await service.ensure_fresh(server, must_not_call)
    assert len(active) == 1


@pytest.mark.asyncio
async def test_ensure_fresh_rediscovery_after_window_and_failure_fails_closed():
    clock = Clock()
    service, servers, _versions = _service(clock, auto_approve=True)
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    clock.advance(301)

    async def failing(_server):  # noqa: ARG001
        raise TimeoutError("upstream discovery timed out")

    with pytest.raises(JsonRpcError) as exc:
        await service.ensure_fresh(server, failing)
    assert exc.value.code == UPSTREAM_UNAVAILABLE