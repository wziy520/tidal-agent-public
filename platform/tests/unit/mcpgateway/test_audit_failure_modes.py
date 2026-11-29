"""Audit writer failure modes: list/discovery degradation and fail-closed calls."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.errors import AuditUnavailable
from tidal.adapters.memory import MemoryAuditRepo

from .common import RecordingMetrics

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Principal:
    uid = "u-1"
    tenant_id = "tenant-1"
    task_id = "task-1"


class BrokenAuditRepo:
    async def append(self, entry):  # noqa: ANN001, ARG002
        raise RuntimeError("audit store down")

    async def query(self, tenant_id, page, limit):  # noqa: ANN001, ARG002
        raise NotImplementedError


@pytest.mark.asyncio
async def test_discovery_audit_serialises_sorted_tool_names():
    repo = MemoryAuditRepo()
    writer = AuditWriter(repo, fail_mode="closed", clock=lambda: NOW)

    written = await writer.record_discovery(
        trace_id="trace-discovery",
        principal=Principal(),
        server_name="github",
        discovered=["zeta", "alpha"],
        frozen=["beta"],
    )

    assert written is True
    entries, total = await repo.query("tenant-1", 1, 10)
    assert total == 1
    entry = entries[0]
    assert entry.action == "mcp.tools.discovery"
    assert entry.payload["discovered"] == ["alpha", "zeta"]
    assert entry.payload["frozen"] == ["beta"]
    assert await repo.verify_chain() is True


@pytest.mark.asyncio
async def test_discovery_audit_degradation_is_metric_only():
    metrics = RecordingMetrics()
    writer = AuditWriter(
        BrokenAuditRepo(), fail_mode="closed", clock=lambda: NOW, metrics=metrics
    )

    written = await writer.record_discovery(
        trace_id="trace-discovery",
        principal=Principal(),
        server_name="github",
        discovered=["search"],
        frozen=[],
    )

    assert written is False
    assert any(
        call[0] == "audit_failure" and call[1] == ("github",)
        for call in metrics.calls
    )


@pytest.mark.asyncio
async def test_list_audit_degradation_emits_metric_and_returns_false():
    metrics = RecordingMetrics()
    writer = AuditWriter(
        BrokenAuditRepo(), fail_mode="closed", clock=lambda: NOW, metrics=metrics
    )

    assert (
        await writer.record_list(
            trace_id="trace-list",
            principal=Principal(),
            server_name="github",
            tool_count=2,
        )
        is False
    )
    assert [call[0] for call in metrics.calls] == ["audit_failure"]


@pytest.mark.asyncio
async def test_call_audit_open_mode_degrades_with_metric():
    metrics = RecordingMetrics()
    writer = AuditWriter(
        BrokenAuditRepo(), fail_mode="open", clock=lambda: NOW, metrics=metrics
    )

    await writer.record_call(
        trace_id="trace-open",
        principal=Principal(),
        server_name="github",
        tool_name="search",
        tool_uid="u" * 64,
        args_hash="a" * 64,
        decision="allowed",
    )

    assert any(call[0] == "audit_failure" for call in metrics.calls)


@pytest.mark.asyncio
async def test_call_audit_closed_mode_raises_after_metric():
    metrics = RecordingMetrics()
    writer = AuditWriter(
        BrokenAuditRepo(), fail_mode="closed", clock=lambda: NOW, metrics=metrics
    )

    with pytest.raises(AuditUnavailable):
        await writer.record_call(
            trace_id="trace-closed",
            principal=Principal(),
            server_name="github",
            tool_name="search",
            tool_uid="u" * 64,
            args_hash="a" * 64,
            decision="allowed",
        )
    assert any(call[0] == "audit_failure" for call in metrics.calls)