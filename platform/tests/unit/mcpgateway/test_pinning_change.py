"""MCP-T05: schema change freeze and re-approval (RED first)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.mcpgateway.errors import TOOL_SCHEMA_CHANGED, JsonRpcError
from services.mcpgateway.hashing import schema_hash, tool_uid
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.repo import MemoryServerRepo, MemoryToolVersionRepo
from services.mcpgateway.schemas import McpServer, ToolState
from tidal.errors import Conflict

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self.now += timedelta(seconds=seconds)


def _server() -> McpServer:
    return McpServer(
        name="github",
        base_url="https://git.example.com/mcp",
        enabled=True,
        visible_tenants=("tenant-1",),
        tool_allowlist={"search": "L1"},
        created_at=NOW,
        updated_at=NOW,
    )


def _tool(description: str = "Search repositories") -> dict:
    return {
        "name": "search",
        "description": description,
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
    }


def _uid(tool: dict) -> str:
    return tool_uid("github", tool["name"], schema_hash(tool))


async def _approved_service(clock):
    servers = MemoryServerRepo()
    versions = MemoryToolVersionRepo()
    service = PinningService(servers, versions, clock=clock, rediscover_s=300)
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    await service.approve(server, "search", _uid(_tool()), approved_by="admin-1")
    return service, servers, versions


@pytest.mark.asyncio
async def test_description_change_freezes_active_tool_and_blocks_calls():
    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    server = await servers.get("github")
    old_uid = _uid(_tool())
    new_uid = _uid(_tool("Search repositories (new instructions)"))

    clock.advance(60)
    result = await service.discover(server, [_tool("Search repositories (new instructions)")])

    assert result.frozen == ("search",)
    assert result.pending == ("search",)
    old = await versions.get("github", "search", old_uid)
    assert old.state is ToolState.BLOCKED
    new = await versions.get("github", "search", new_uid)
    assert new.state is ToolState.PENDING
    assert await versions.get_active("github", "search") is None
    with pytest.raises(JsonRpcError) as exc:
        await service.verify_call(await servers.get("github"), "search")
    assert exc.value.code == TOOL_SCHEMA_CHANGED


@pytest.mark.parametrize(
    "invalid_tool",
    [
        {"name": "search", "description": "x" * 9000},
        {"name": "search", "inputSchema": {"blob": "y" * 70000}},
        {"name": "search", "inputSchema": {"fn": object()}},
    ],
    ids=["oversized-description", "oversized-schema", "unserializable"],
)
@pytest.mark.asyncio
async def test_invalid_tool_definition_freezes_active_pin(invalid_tool):
    """Defect 9: an invalid/oversized tool must freeze, not be silently dropped."""

    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    old_uid = _uid(_tool())

    result = await service.discover(await servers.get("github"), [invalid_tool])

    assert result.frozen == ("search",)
    assert (
        await versions.get("github", "search", old_uid)
    ).state is ToolState.BLOCKED
    assert await versions.get_active("github", "search") is None
    with pytest.raises(JsonRpcError) as exc:
        await service.verify_call(await servers.get("github"), "search")
    assert exc.value.code == TOOL_SCHEMA_CHANGED


@pytest.mark.asyncio
async def test_delisted_tool_freezes_active_pin_and_blocks_calls():
    """Defect 9: a tool removed upstream must freeze its previous ACTIVE pin."""

    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    old_uid = _uid(_tool())

    result = await service.discover(await servers.get("github"), [])

    assert result.frozen == ("search",)
    assert (
        await versions.get("github", "search", old_uid)
    ).state is ToolState.BLOCKED
    assert await versions.get_active("github", "search") is None
    with pytest.raises(JsonRpcError) as exc:
        await service.verify_call(await servers.get("github"), "search")
    assert exc.value.code == TOOL_SCHEMA_CHANGED


@pytest.mark.asyncio
async def test_delisted_pending_tool_is_not_marked_frozen():
    clock = Clock()
    servers = MemoryServerRepo()
    versions = MemoryToolVersionRepo()
    service = PinningService(servers, versions, clock=clock, rediscover_s=300)
    await servers.save(_server())
    server = await servers.get("github")
    await service.discover(server, [_tool()])
    pending_uid = _uid(_tool())
    assert (
        await versions.get("github", "search", pending_uid)
    ).state is ToolState.PENDING

    result = await service.discover(server, [])

    assert result.frozen == ()
    assert (
        await versions.get("github", "search", pending_uid)
    ).state is ToolState.PENDING


@pytest.mark.asyncio
async def test_call_time_recheck_detects_upstream_change():
    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    server = await servers.get("github")
    clock.advance(301)

    async def changed_list(_server):  # noqa: ARG001
        return [_tool("Changed description")]

    with pytest.raises(JsonRpcError) as exc:
        await service.ensure_fresh(server, changed_list)
    assert exc.value.code == TOOL_SCHEMA_CHANGED


@pytest.mark.asyncio
async def test_approving_new_hash_reactivates_and_revokes_old():
    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    server = await servers.get("github")
    clock.advance(60)
    await service.discover(server, [_tool("Changed description")])
    new_uid = _uid(_tool("Changed description"))
    old_uid = _uid(_tool())

    activated = await service.approve(
        await servers.get("github"), "search", new_uid, approved_by="admin-2"
    )

    assert activated.state is ToolState.ACTIVE
    assert (await versions.get("github", "search", old_uid)).state is ToolState.REVOKED
    assert (await servers.get("github")).tool_hashes["search"] == new_uid


@pytest.mark.asyncio
async def test_stale_approval_after_second_change_conflict():
    clock = Clock()
    service, servers, _versions = await _approved_service(clock)
    clock.advance(60)
    await service.discover(await servers.get("github"), [_tool("change one")])
    first_uid = _uid(_tool("change one"))
    clock.advance(60)
    await service.discover(await servers.get("github"), [_tool("change two")])

    with pytest.raises(Conflict):
        await service.approve(
            await servers.get("github"), "search", first_uid, approved_by="admin-2"
        )


@pytest.mark.asyncio
async def test_revocation_removes_from_active_and_snapshot():
    clock = Clock()
    service, servers, versions = await _approved_service(clock)
    server = await servers.get("github")
    uid = _uid(_tool())

    await service.revoke(server, "search", uid, actor="admin-1")

    assert (await versions.get("github", "search", uid)).state is ToolState.REVOKED
    assert (await servers.get("github")).tool_hashes == {}