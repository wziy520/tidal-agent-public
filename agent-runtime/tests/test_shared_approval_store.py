"""Multi-replica consistency for the durable approval store."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tidal_runtime.step_handlers.approval_gate import ApprovalRecord
from tidal_runtime.step_handlers.approval_store import FileApprovalStore

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _record(required: int = 2) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id="ap-shared-1",
        action="git.create_merge_request",
        args_hash="a" * 64,
        approvers=("u1", "u2"),
        approved_by=(),
        required=required,
        state="pending",
        created_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        token="approval-v1:token",
    )


async def test_two_replicas_approve_without_losing_updates(tmp_path) -> None:
    path = tmp_path / "approvals.json"
    replica_a = FileApprovalStore(path)
    replica_b = FileApprovalStore(path)
    await replica_a.upsert(_record())

    first, second = await asyncio.gather(
        replica_a.approve("ap-shared-1", "u1", NOW),
        replica_b.approve("ap-shared-1", "u2", NOW),
    )
    # The first writer's return value is its own snapshot; the second writer
    # must have observed it (no lost update) and completed the gate.
    assert set(first.approved_by) == {"u1"}
    assert set(second.approved_by) == {"u1", "u2"}
    assert second.state == "approved"

    fresh = FileApprovalStore(path)
    stored = await fresh.get("ap-shared-1")
    assert stored is not None
    assert set(stored.approved_by) == {"u1", "u2"}
    assert stored.state == "approved"


async def test_reject_and_approve_across_replicas_is_visible(tmp_path) -> None:
    path = tmp_path / "approvals.json"
    replica_a = FileApprovalStore(path)
    replica_b = FileApprovalStore(path)
    await replica_a.upsert(_record(required=1))
    rejected = await replica_b.reject("ap-shared-1", "u1")
    assert rejected.state == "rejected"
    assert (await replica_a.get("ap-shared-1")).state == "rejected"

    with pytest.raises(ValueError, match="rejected"):
        await replica_a.approve("ap-shared-1", "u2", NOW)