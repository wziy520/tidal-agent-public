"""MemoryChangesetStore optimistic locking and lookups (E4-T2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services.distributor.changeset_store import MemoryChangesetStore
from tidal.changeset import Changeset, ChangesetState, ChangesetTarget, DistributionPlan
from tidal.errors import Conflict

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _plan(**overrides) -> DistributionPlan:
    data = {
        "plan_id": "p" * 32,
        "task_id": "t" * 32,
        "owner_uid": "u-1",
        "targets": (
            ChangesetTarget(
                repo="org/a",
                base_branch="main",
                head_branch="tidal/abc",
                change_hash="a" * 16,
            ),
        ),
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return DistributionPlan(**data)


def _cs(**overrides) -> Changeset:
    data = {
        "changeset_id": "c" * 32,
        "plan_id": "p" * 32,
        "repo": "org/a",
        "base_branch": "main",
        "head_branch": "tidal/abc",
        "updated_at": NOW,
    }
    data.update(overrides)
    return Changeset(**data)


async def test_plan_save_rejects_stale_updates() -> None:
    store = MemoryChangesetStore()
    await store.save_plan(_plan(updated_at=NOW + timedelta(seconds=1)))
    with pytest.raises(Conflict):
        await store.save_plan(_plan(updated_at=NOW))


async def test_changeset_save_rejects_stale_updates() -> None:
    store = MemoryChangesetStore()
    await store.save_changeset(_cs(updated_at=NOW + timedelta(seconds=1)))
    with pytest.raises(Conflict):
        await store.save_changeset(_cs(updated_at=NOW))


async def test_lookups_and_ordering() -> None:
    store = MemoryChangesetStore()
    await store.save_plan(
        _plan(
            plan_id="b" * 32,
            created_at=NOW + timedelta(seconds=1),
            updated_at=NOW + timedelta(seconds=1),
        )
    )
    await store.save_plan(_plan(plan_id="a" * 32, created_at=NOW))
    plans = await store.plans_by_task("t" * 32)
    assert [plan.plan_id for plan in plans] == ["a" * 32, "b" * 32]
    assert await store.get_plan("a" * 32) == plans[0]

    await store.save_changeset(_cs(changeset_id="b" * 32, repo="org/b"))
    await store.save_changeset(
        _cs(changeset_id="a" * 32, repo="org/a", state=ChangesetState.FAILED, error="x")
    )
    rows = await store.changesets("p" * 32)
    assert [row.repo for row in rows] == ["org/a", "org/b"]
    assert [row.changeset_id for row in await store.by_state(ChangesetState.FAILED)] == [
        "a" * 32
    ]
    assert (await store.get_changeset("a" * 32)).repo == "org/a"
    assert await store.get_changeset("missing") is None