"""Iter4-A1: egress audit events are durable and hash-chained."""

from __future__ import annotations

import json

import pytest

from services.egressgateway.audit import (
    GENESIS_CHAIN,
    EgressAuditEvent,
    JsonlEgressAuditSink,
)


def event(url: str = "https://llm.corp.internal/v1/chat") -> EgressAuditEvent:
    return EgressAuditEvent(
        uid="u-1",
        tenant_id="tenant-1",
        method="POST",
        url=url,
        host="llm.corp.internal",
        port=443,
        decision="allow",
        reason="allowed",
    )


async def test_jsonl_sink_writes_hash_chained_event(tmp_path) -> None:
    path = tmp_path / "egress-audit.jsonl"
    sink = JsonlEgressAuditSink(path)
    await sink.append(event())
    await sink.append(event("https://files.corp.internal/v1/x"))
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(lines) == 2
    assert lines[0]["prev_hash"] == GENESIS_CHAIN
    assert lines[1]["prev_hash"] == lines[0]["hash"]
    assert sink.prev_hash == lines[1]["hash"]
    assert sink.verify() is True
    assert path.stat().st_mode & 0o777 == 0o600


async def test_jsonl_sink_detects_tampering(tmp_path) -> None:
    path = tmp_path / "egress-audit.jsonl"
    sink = JsonlEgressAuditSink(path)
    await sink.append(event())
    document = json.loads(path.read_text().splitlines()[0])
    document["event"]["decision"] = "deny"
    path.write_text(json.dumps(document) + "\n")
    assert sink.verify() is False
    with pytest.raises(ValueError, match="chain"):
        JsonlEgressAuditSink(path)


def test_jsonl_sink_refuses_corrupt_tail_at_startup(tmp_path) -> None:
    path = tmp_path / "egress-audit.jsonl"
    path.write_text("{not-json\n")
    with pytest.raises(ValueError):
        JsonlEgressAuditSink(path)


async def test_jsonl_sink_continues_chain_after_restart(tmp_path) -> None:
    path = tmp_path / "egress-audit.jsonl"
    first = JsonlEgressAuditSink(path)
    await first.append(event())
    second = JsonlEgressAuditSink(path)
    assert second.prev_hash == first.prev_hash
    await second.append(event("https://llm.corp.internal/v1/other"))
    assert second.verify() is True