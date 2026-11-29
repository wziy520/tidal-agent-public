"""MCP-T09 integration: every call audited, fail-closed on audit outage (RED)."""

from __future__ import annotations

import pytest

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.errors import INTERNAL_ERROR, JsonRpcError

from .conftest import build_harness, principal


class BrokenAuditRepo:
    async def append(self, entry):  # noqa: ARG002
        raise RuntimeError("audit store down")

    async def query(self, tenant_id, page, limit):  # pragma: no cover
        raise NotImplementedError


@pytest.mark.asyncio
async def test_allowed_and_denied_calls_share_one_hash_chain():
    harness = await build_harness()
    await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    with pytest.raises(JsonRpcError):
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "delete_all", "arguments": {}}),
        )

    entries, total = await harness.audit_repo.query("tenant-1", 1, 10)
    assert total == 2
    decisions = {entry.payload["decision"] for entry in entries}
    assert decisions == {"allowed", "denied"}
    assert await harness.audit_repo.verify_chain() is True


@pytest.mark.asyncio
async def test_closed_mode_audit_outage_rejects_tool_result():
    harness = await build_harness(
        audit_writer=AuditWriter(BrokenAuditRepo(), fail_mode="closed")
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == INTERNAL_ERROR
    assert exc.value.data["code"] == "AUDIT_UNAVAILABLE"
    assert harness.calls  # the result was discarded, never returned to the agent


@pytest.mark.asyncio
async def test_tools_list_survives_audit_outage():
    harness = await build_harness(
        audit_writer=AuditWriter(BrokenAuditRepo(), fail_mode="closed")
    )
    outcome = await harness.service.handle(
        principal(), "github", await harness.rpc("tools/list")
    )
    assert len(outcome.body["result"]["tools"]) == 2