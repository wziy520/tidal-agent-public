"""E7a: in-memory policy/live stores and hot-reload semantics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services.scheduler.policy import PolicyRuntime, is_policy_newer
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from tidal.errors import Conflict
from tidal.scheduling_policy import SchedulingPolicy, default_policy

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


async def test_memory_store__save_and_load_roundtrip() -> None:
    store = MemoryPolicyStore()
    assert await store.load() is None
    policy = default_policy(now=NOW, updated_by="admin")
    await store.save(policy)
    loaded = await store.load()
    assert loaded == policy
    assert await store.version() == 1


async def test_memory_store__stale_save_is_rejected() -> None:
    store = MemoryPolicyStore()
    first = default_policy(now=NOW)
    second = first.apply_draft(
        first.to_draft(), actor="a", now=NOW + timedelta(minutes=1)
    )
    await store.save(second)
    with pytest.raises(Conflict):
        await store.save(first)


async def test_memory_store__concurrent_save_uses_versions() -> None:
    store = MemoryPolicyStore()
    v1 = default_policy(now=NOW)
    await store.save(v1)
    v2 = v1.apply_draft(v1.to_draft(), actor="a", now=NOW + timedelta(seconds=1))
    await store.save(v2)
    assert (await store.load()).version == 2  # type: ignore[union-attr]


async def test_policy_runtime__hot_reloads_on_version_change() -> None:
    store = MemoryPolicyStore()
    runtime = PolicyRuntime(store)
    assert runtime.policy is None
    await runtime.refresh()
    assert runtime.policy is None

    v1 = default_policy(now=NOW)
    await store.save(v1)
    assert await runtime.refresh() is v1
    assert runtime.version == 1

    v2 = v1.apply_draft(
        v1.to_draft().model_copy(
            update={"volume": v1.volume.model_copy(update={"admission_rate_per_cycle": 1})}
        ),
        actor="a",
        now=NOW + timedelta(seconds=5),
    )
    await store.save(v2)
    refreshed = await runtime.refresh()
    assert refreshed is not None
    assert refreshed.version == 2
    assert refreshed.volume.admission_rate_per_cycle == 1
    assert runtime.version == 2


class FlakyStore:
    def __init__(self, policy: SchedulingPolicy) -> None:
        self.policy = policy
        self.fail = False

    async def load(self) -> SchedulingPolicy | None:
        if self.fail:
            raise RuntimeError("pg down")
        return self.policy

    async def save(self, policy: SchedulingPolicy) -> None:
        self.policy = policy

    async def version(self) -> int:
        return self.policy.version


async def test_policy_runtime__load_failure_keeps_last_known_policy() -> None:
    policy = default_policy(now=NOW)
    store = FlakyStore(policy)
    runtime = PolicyRuntime(store)
    await runtime.refresh()
    store.fail = True
    assert await runtime.refresh() is policy
    assert runtime.load_failures == 1


async def test_policy_runtime__enforce_flag_requires_enforce_mode() -> None:
    store = MemoryPolicyStore()
    runtime = PolicyRuntime(store)
    v1 = default_policy(now=NOW)
    await store.save(v1)
    await runtime.refresh()
    assert runtime.enforced is True
    v2 = v1.apply_draft(
        v1.to_draft().model_copy(update={"mode": "shadow"}),
        actor="a",
        now=NOW + timedelta(seconds=1),
    )
    await store.save(v2)
    await runtime.refresh()
    assert runtime.enforced is False


async def test_policy_runtime__deleted_row_reverts_to_default() -> None:
    """P2-10: a deleted override (version tombstone 0) rolls back the default."""

    class TombstoneStore:
        def __init__(self) -> None:
            self.policy: SchedulingPolicy | None = default_policy(now=NOW)

        async def load(self) -> SchedulingPolicy | None:
            return self.policy

        async def save(self, policy: SchedulingPolicy) -> None:
            self.policy = policy

        async def version(self) -> int:
            return 0 if self.policy is None else self.policy.version

    store = TombstoneStore()
    runtime = PolicyRuntime(store)
    first = await runtime.refresh()
    assert first is not None

    store.policy = None  # administrator deleted the row
    reverted = await runtime.refresh()
    assert reverted is not None
    assert reverted.version == 1
    assert runtime.version == 0

    # A re-created v1 override must be accepted after the tombstone reset.
    store.policy = default_policy(now=NOW, updated_by="admin")
    reloaded = await runtime.refresh()
    assert reloaded is not None
    assert reloaded.updated_by == "admin"


def test_is_policy_newer() -> None:
    older = default_policy(now=NOW)
    newer = older.apply_draft(older.to_draft(), actor="a", now=NOW + timedelta(seconds=1))
    assert is_policy_newer(newer, older) is True
    assert is_policy_newer(older, newer) is False
    assert is_policy_newer(older, older) is False
    assert is_policy_newer(older, None) is True


async def test_memory_live_store__roundtrip() -> None:
    store = MemoryLiveStore()
    assert await store.read() is None
    await store.write({"running": 3, "admitted": 1})
    assert await store.read() == {"running": 3, "admitted": 1}