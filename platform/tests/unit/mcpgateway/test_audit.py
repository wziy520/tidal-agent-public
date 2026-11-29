"""MCP-T09: synchronous fail-closed audit with hash chaining (RED first)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.errors import AuditUnavailable
from tidal.adapters.memory import MemoryAuditRepo

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Principal:
    uid = "u-1"
    tenant_id = "tenant-1"
    task_id = "task-1"


class BrokenAuditRepo:
    async def append(self, entry):  # noqa: ARG002
        raise RuntimeError("audit store down")

    async def query(self, tenant_id, page, limit):  # pragma: no cover
        raise NotImplementedError


async def _record(writer: AuditWriter, decision: str = "allowed", **overrides):
    fields = {
        "trace_id": "trace-1",
        "principal": Principal(),
        "server_name": "github",
        "tool_name": "search",
        "tool_uid": "u" * 64,
        "args_hash": "a" * 64,
        "decision": decision,
        "deny_reason": None,
        "policy_version": "v1",
        "upstream_status": 200,
        "latency_ms": 12,
        "result_bytes": 345,
        "redactions": 1,
        "truncated": False,
        "estimated": False,
    }
    fields.update(overrides)
    await writer.record_call(**fields)


@pytest.mark.asyncio
async def test_allowed_and_denied_calls_produce_complete_entries():
    repo = MemoryAuditRepo()
    writer = AuditWriter(repo, fail_mode="closed", clock=lambda: NOW)

    await _record(writer)
    await _record(writer, decision="denied", deny_reason="tool_forbidden", upstream_status=None)

    entries, total = await repo.query("tenant-1", 1, 10)
    assert total == 2
    payload = entries[0].payload
    for key in (
        "trace_id",
        "tenant_id",
        "user_id",
        "task_id",
        "server_name",
        "tool_name",
        "tool_uid",
        "args_hash",
        "decision",
        "deny_reason",
        "policy_version",
        "upstream_status",
        "latency_ms",
        "result_bytes",
        "redactions",
        "truncated",
        "estimated",
    ):
        assert key in payload
    assert payload["decision"] == "denied"
    assert payload["deny_reason"] == "tool_forbidden"
    assert entries[0].action == "mcp.tools.call"
    assert await repo.verify_chain() is True


@pytest.mark.asyncio
async def test_audit_payload_never_contains_raw_arguments_or_results():
    repo = MemoryAuditRepo()
    writer = AuditWriter(repo, fail_mode="closed", clock=lambda: NOW)
    await _record(writer)
    serialized = json.dumps(
        [entry.model_dump(mode="json") for entry in (await repo.query(None, 1, 10))[0]]
    )
    assert "sk-secretvalue1234567890" not in serialized
    assert "SELECT * FROM secrets" not in serialized
    assert '"arguments":' not in serialized
    assert '"result":' not in serialized


@pytest.mark.asyncio
async def test_closed_mode_rejects_call_when_audit_unavailable():
    writer = AuditWriter(BrokenAuditRepo(), fail_mode="closed", clock=lambda: NOW)
    with pytest.raises(AuditUnavailable):
        await _record(writer)


@pytest.mark.asyncio
async def test_open_mode_degrades_without_raising():
    writer = AuditWriter(BrokenAuditRepo(), fail_mode="open", clock=lambda: NOW)
    await _record(writer)  # must not raise


@pytest.mark.asyncio
async def test_tools_list_audit_failure_is_only_degraded():
    writer = AuditWriter(BrokenAuditRepo(), fail_mode="closed", clock=lambda: NOW)
    assert (
        await writer.record_list(
            trace_id="trace-2",
            principal=Principal(),
            server_name="github",
            tool_count=3,
        )
        is False
    )