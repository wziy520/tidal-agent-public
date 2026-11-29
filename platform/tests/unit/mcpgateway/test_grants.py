"""MCP-T08: tenant -> server authorization matrix (RED first)."""

from __future__ import annotations

import json

import pytest

from services.mcpgateway.errors import FORBIDDEN, JsonRpcError

from .conftest import TOOLS, build_harness, principal


@pytest.mark.asyncio
async def test_tools_list_filters_by_grant_and_level():
    harness = await build_harness(
        grant_levels={"search": "L1", "create_issue": "L0"}
    )
    outcome = await harness.service.handle(
        principal(), "github", await harness.rpc("tools/list")
    )
    names = {tool["name"] for tool in outcome.body["result"]["tools"]}
    assert names == {"search"}
    search = outcome.body["result"]["tools"][0]
    assert search["inputSchema"] == TOOLS[0]["inputSchema"]


@pytest.mark.asyncio
async def test_tenant_without_grant_is_denied_everywhere():
    harness = await build_harness()
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(tenant="tenant-stranger"), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == FORBIDDEN

    with pytest.raises(JsonRpcError) as call_exc:
        await harness.service.handle(
            principal(tenant="tenant-stranger"),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert call_exc.value.code == FORBIDDEN
    assert harness.calls == []


@pytest.mark.asyncio
async def test_grant_downgrade_to_l0_hides_and_blocks_tool():
    harness = await build_harness(grant_levels={"search": "L0", "create_issue": "L0"})
    outcome = await harness.service.handle(
        principal(), "github", await harness.rpc("tools/list")
    )
    assert outcome.body["result"]["tools"] == []

    with pytest.raises(JsonRpcError):
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert harness.calls == []


@pytest.mark.asyncio
async def test_downgraded_write_tool_uses_the_effective_level():
    """Spec 2.4: approval follows the grant-adjusted level, not the server list.

    The tenant downgraded the write tool to L1, so no approval token is needed;
    the call reaches the upstream exactly once.
    """

    harness = await build_harness(grant_levels={"create_issue": "L1"})
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc(
            "tools/call", {"name": "create_issue", "arguments": {"title": "x"}}
        ),
    )
    assert outcome.status == 200
    assert [call["method"] for call in harness.calls] == ["tools/call"]


@pytest.mark.asyncio
async def test_cross_tenant_denial_is_audited():
    harness = await build_harness()
    with pytest.raises(JsonRpcError):
        await harness.service.handle(
            principal(tenant="tenant-other"),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    entries, total = await harness.audit_repo.query("tenant-other", 1, 10)
    assert total == 1
    payload = entries[0].payload
    assert payload["decision"] == "denied"
    assert payload["tenant_id"] == "tenant-other"
    assert payload["deny_reason"]
    assert json.dumps(entries[0].model_dump(mode="json"))


@pytest.mark.asyncio
async def test_unknown_server_is_not_enumerable():
    harness = await build_harness()
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(principal(), "no-such-server", await harness.rpc("ping"))
    assert exc.value.code == FORBIDDEN

    server = await harness.registry.server_record("github")
    await harness.registry.patch(
        "github", {"enabled": False}, if_match=server.version, actor="admin-1"
    )
    with pytest.raises(JsonRpcError):
        await harness.service.handle(principal(), "github", await harness.rpc("ping"))