"""Iteration 9: concurrent approval signatures use optimistic locking (CAS)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from services.apiserver.auth.jwt import Principal
from services.apiserver.services.task_approval_service import TaskApprovalService
from tidal.task_approval import (
    MemoryTaskApprovalStore,
    TaskApproval,
    merge_approval,
)

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


def _record(**overrides) -> TaskApproval:
    values = {
        "approval_id": "ap-cas-1",
        "task_id": "task-cas-1",
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "action": "release",
        "args_hash": "hash",
        "approvers": ("rev-a", "rev-b"),
        "approved_by": (),
        "required": 2,
        "state": "pending",
        "policy": "four_eyes",
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return TaskApproval(**values)


def _principal(uid: str) -> Principal:
    return Principal(uid=uid, tenant_id="t1", role="reviewer")


class _RacingStore(MemoryTaskApprovalStore):
    """Yield between read and CAS so both signers read the same generation."""

    async def get(self, approval_id: str) -> TaskApproval | None:
        await asyncio.sleep(0)
        return await super().get(approval_id)


class _Audit:
    def __init__(self) -> None:
        self.entries: list[dict[str, object]] = []

    async def append(self, **kwargs) -> str:
        self.entries.append(kwargs)
        return "hash"


def test_cas_rejects_a_stale_writer_and_keeps_the_first_signature() -> None:
    async def _run() -> None:
        store = MemoryTaskApprovalStore()
        original = _record()
        await store.upsert(original)
        first = original.with_approval("rev-a", NOW)
        second = original.with_approval("rev-b", NOW)

        assert await store.compare_and_swap(first, expected=original) == first
        assert await store.compare_and_swap(second, expected=original) is None

        reloaded = await store.get(original.approval_id)
        assert reloaded is not None
        merged = reloaded.with_approval("rev-b", NOW)
        assert await store.compare_and_swap(merged, expected=reloaded) == merged
        final = await store.get(original.approval_id)
        assert final is not None
        assert final.approved_by == ("rev-a", "rev-b")
        assert final.state == "approved"
        assert final.required == 2

    asyncio.run(_run())


def test_two_concurrent_signers_both_persist_through_service_retry() -> None:
    async def _run() -> None:
        store = _RacingStore()
        await store.upsert(_record())
        audit = _Audit()
        service = TaskApprovalService(
            store,
            SimpleNamespace(tasks=None),
            audit,
            clock=lambda: NOW,
        )

        await asyncio.gather(
            service.approve(
                principal=_principal("rev-a"),
                task_id="task-cas-1",
                approval_id="ap-cas-1",
            ),
            service.approve(
                principal=_principal("rev-b"),
                task_id="task-cas-1",
                approval_id="ap-cas-1",
            ),
        )

        final = await store.get("ap-cas-1")
        assert final is not None
        assert set(final.approved_by) == {"rev-a", "rev-b"}
        assert final.state == "approved"
        assert len(audit.entries) == 2

    asyncio.run(_run())


def test_merge_keeps_signatures_but_resets_on_a_new_args_hash() -> None:
    existing = _record(approved_by=("rev-a",))
    redispatch = _record()
    merged = merge_approval(existing, redispatch)
    assert merged.approved_by == ("rev-a",)
    assert merged.state == "pending"

    new_generation = _record(args_hash="new-hash")
    replaced = merge_approval(existing, new_generation)
    assert replaced.approved_by == ()
    assert replaced.args_hash == "new-hash"


def test_merge_preserves_a_rejection_on_redispatched_gate() -> None:
    existing = _record(approved_by=("rev-a",), state="rejected")
    merged = merge_approval(existing, _record())
    assert merged.state == "rejected"
    assert merged.approved_by == ("rev-a",)