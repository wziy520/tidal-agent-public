"""S-08 (unit side): CAS task store, SKIP-LOCKED-like queue and state stores."""

from __future__ import annotations

from datetime import timedelta

import fakeredis.aioredis
import pytest

from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
    MemorySnapshotStore,
    RedisGateStateStore,
    RedisSnapshotStore,
)
from services.scheduler.ports import (
    DispatchQueueStore,
    GateStateStore,
    SchedulerTaskStore,
)
from services.scheduler.window_state import WindowPhase, WindowState
from tests.conftest import FIXED_NOW, FakeClock, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryTaskRepo, MemoryTenantRepo
from tidal.errors import Conflict, ValidationError
from tidal.models import HeadroomSnapshot, TaskState


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def test_task_store__cas_success_and_event() -> None:
    repo = MemoryTaskRepo()
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await repo.save(task)
    store = MemorySchedulerTaskStore(repo)
    result = await store.cas_transition(
        task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW, reason="admit"
    )
    assert result is not None
    updated, event = result
    assert updated.state is TaskState.ADMITTED
    assert event.from_state is TaskState.QUEUED
    assert event.to_state is TaskState.ADMITTED


async def test_task_store__cas_mismatch__none_and_no_change() -> None:
    task = make_task(state=TaskState.RUNNING)
    repo = MemoryTaskRepo()
    await repo.save(task)
    store = MemorySchedulerTaskStore(repo)
    assert (
        await store.cas_transition(
            task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
        )
        is None
    )
    assert (await store.get(task.id)).state is TaskState.RUNNING


async def test_task_store__running_transition_increments_attempts() -> None:
    task = make_task(state=TaskState.ADMITTED, attempts=1)
    repo = MemoryTaskRepo()
    await repo.save(task)
    store = MemorySchedulerTaskStore(repo)
    result = await store.cas_transition(
        task.id, TaskState.ADMITTED, TaskState.RUNNING, FIXED_NOW
    )
    assert result is not None
    assert result[0].attempts == 2


async def test_task_store__stale_clock_rejected() -> None:
    task = make_task(state=TaskState.QUEUED, updated_at=FIXED_NOW + timedelta(hours=1))
    repo = MemoryTaskRepo()
    await repo.save(task)
    store = MemorySchedulerTaskStore(repo)
    with pytest.raises(ValidationError):
        await store.cas_transition(
            task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
        )


async def test_queue__enqueue_duplicate__conflict() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    entry = make_entry()
    await queue.enqueue(entry)
    with pytest.raises(Conflict):
        await queue.enqueue(entry)


async def test_queue__dequeue_two_phase__every_tenant_sampled_and_no_duplicates() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    for i in range(4):
        await queue.enqueue(make_entry(task_id=f"a{i}", tenant_id="a", enqueue_seq=i))
    for i in range(4):
        await queue.enqueue(make_entry(task_id=f"b{i}", tenant_id="b", enqueue_seq=100 + i))
    batch = await queue.dequeue_batch(limit=3, exclude_tenants=frozenset())
    assert len(batch) == 3
    assert {e.tenant_id for e in batch} == {"a", "b"}
    assert len({e.task_id for e in batch}) == 3
    # A second consumer cannot see the claimed rows.
    second = await queue.dequeue_batch(limit=10, exclude_tenants=frozenset())
    assert not ({e.task_id for e in batch} & {e.task_id for e in second})


async def test_queue__exclude_tenants_and_run_after() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await queue.enqueue(make_entry(task_id="a0", tenant_id="a"))
    await queue.enqueue(
        make_entry(task_id="b0", tenant_id="b", run_after=FIXED_NOW + timedelta(minutes=5))
    )
    batch = await queue.dequeue_batch(limit=10, exclude_tenants=frozenset({"a"}))
    assert batch == []


async def test_queue__requeue_returns_entry_and_position() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    entry = make_entry(task_id="a0")
    await queue.enqueue(entry)
    assert await queue.position("a0") == 1
    claimed = await queue.dequeue_batch(1, frozenset())
    assert await queue.position("a0") == 0
    await queue.requeue(entry)
    assert await queue.position("a0") == 1
    assert claimed[0].task_id == "a0"


async def test_queue__complete_removes_from_depth_and_requeue_task_reopens() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await queue.enqueue(make_entry(task_id="a0"))
    await queue.complete("a0")
    assert (await queue.depth())["__global__"] == 0
    assert await queue.requeue_task("a0", run_after=FIXED_NOW + timedelta(hours=1))
    assert await queue.requeue_task("missing") is False
    assert await queue.dequeue_batch(10, frozenset()) == []
    assert (await queue.depth())["__global__"] == 1


async def test_queue__claim_lease_expiry__reclaimable() -> None:
    clock = FakeClock()
    queue = MemorySchedulerQueue(clock=clock.now, claim_lease_s=30)
    entry = make_entry(task_id="a0")
    await queue.enqueue(entry)
    assert len(await queue.dequeue_batch(10, frozenset())) == 1
    assert await queue.dequeue_batch(10, frozenset()) == []
    clock.advance(seconds=31)
    assert (await queue.dequeue_batch(10, frozenset()))[0].task_id == "a0"
    assert await queue.reclaim_expired() == 0


async def test_queue__depth_reports_global_and_tenants() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await queue.enqueue(make_entry(task_id="a0", tenant_id="a"))
    await queue.enqueue(make_entry(task_id="b0", tenant_id="b"))
    assert await queue.depth() == {"__global__": 2, "a": 1, "b": 1}


async def test_queue__requeue_does_not_downgrade_admitted() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    entry = make_entry(task_id="a0")
    await queue.enqueue(entry)
    batch = await queue.dequeue_batch(10, frozenset(), lease_owner="fence-1")
    await queue.complete("a0", lease_owner="fence-1")
    await queue.requeue(batch[0], lease_owner="fence-1")
    assert (await queue.depth())["__global__"] == 0
    assert await queue.dequeue_batch(10, frozenset()) == []


async def test_queue__stale_fence_cannot_complete_or_requeue() -> None:
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await queue.enqueue(make_entry(task_id="a0"))
    await queue.dequeue_batch(10, frozenset(), lease_owner="fence-1")
    await queue.complete("a0", lease_owner="fence-2")
    assert (await queue.depth())["__global__"] == 0  # still CLAIMED, not QUEUED
    assert await queue.requeue_task("a0", lease_owner="fence-2") is False


async def test_task_store__count_active_includes_admitted_and_list_expired() -> None:
    repo = MemoryTaskRepo()
    store = MemorySchedulerTaskStore(repo)
    await repo.save(make_task(id="r", tenant_id="t", state=TaskState.RUNNING))
    await repo.save(make_task(id="a", tenant_id="t", state=TaskState.ADMITTED))
    await repo.save(make_task(id="q", tenant_id="t", state=TaskState.QUEUED))
    assert await store.count_active("t") == 2
    expired = make_task(
        id="e" * 32,
        tenant_id="t",
        state=TaskState.QUEUED,
        deadline=FIXED_NOW - timedelta(seconds=1),
    )
    await repo.save(expired)
    found = await store.list_expired(FIXED_NOW, 10)
    assert [task.id for task in found] == [expired.id]


async def test_task_store__stale_fence_cas_rejected() -> None:
    task = make_task(state=TaskState.QUEUED)
    repo = MemoryTaskRepo()
    await repo.save(task)
    store = MemorySchedulerTaskStore(repo)
    assert (
        await store.cas_transition(
            task.id,
            TaskState.QUEUED,
            TaskState.ADMITTED,
            FIXED_NOW,
            lease_owner="fence-1",
        )
        is not None
    )
    # A stale leader cannot move ADMITTED -> RUNNING after the fence moved on.
    assert (
        await store.cas_transition(
            task.id,
            TaskState.ADMITTED,
            TaskState.RUNNING,
            FIXED_NOW,
            lease_owner="fence-0",
        )
        is None
    )


def test_adapters_conform_to_protocols() -> None:
    store = MemorySchedulerTaskStore(MemoryTaskRepo())
    queue = MemorySchedulerQueue()
    gate = MemoryGateStateStore()
    assert isinstance(store, SchedulerTaskStore)
    assert isinstance(queue, DispatchQueueStore)
    assert isinstance(gate, GateStateStore)


def _snapshot() -> HeadroomSnapshot:
    return HeadroomSnapshot(
        ts=FIXED_NOW,
        margins={"ttft_p99_s": 0.4},
        headroom=0.4,
        window_open=True,
        admittable=True,
        pool_thresholds={"default": 0.35},
    )


async def test_memory_gate_store__write_read_window_state() -> None:
    store = MemoryGateStateStore()
    assert await store.read() is None
    assert await store.read_window_state() is None
    snapshot = _snapshot()
    await store.write(snapshot, WindowPhase.OPEN, stale_signals=("kv_free_ratio",))
    gate = await store.read()
    assert gate is not None
    assert gate.snapshot.headroom == 0.4
    assert gate.phase is WindowPhase.OPEN
    assert gate.stale_signals == ("kv_free_ratio",)
    state = WindowState(
        phase=WindowPhase.OPEN,
        open=True,
        next_transition_at=None,
        drain_at=None,
        ts=FIXED_NOW,
    )
    await store.write_window_state(state)
    assert await store.read_window_state() == state


async def test_redis_gate_store__roundtrip_and_corruption(redis) -> None:
    store = RedisGateStateStore(redis, ttl_s=30)
    assert await store.read() is None
    await store.write(_snapshot(), WindowPhase.PAUSED_BY_SLO, stale_signals=("psi_cpu",))
    gate = await store.read()
    assert gate is not None
    assert gate.phase is WindowPhase.PAUSED_BY_SLO
    assert gate.stale_signals == ("psi_cpu",)
    state = WindowState(
        phase=WindowPhase.DRAINING,
        open=False,
        next_transition_at=FIXED_NOW,
        drain_at=FIXED_NOW,
        ts=FIXED_NOW,
        headroom=0.1,
    )
    await store.write_window_state(state)
    assert await store.read_window_state() == state
    await redis.set("tidal:gate:state", "{not-json")
    assert await store.read() is None


async def test_memory_snapshot_store__roundtrip_and_ttl() -> None:
    clock = FakeClock()
    store = MemorySnapshotStore(clock=clock.now)
    await store.set_json("k", {"a": 1}, ttl_s=10)
    assert await store.get_json("k") == {"a": 1}
    clock.advance(seconds=11)
    assert await store.get_json("k") is None


async def test_redis_snapshot_store__roundtrip(redis) -> None:
    store = RedisSnapshotStore(redis)
    await store.set_json("tidal:queue:snapshot", {"depth": 3}, ttl_s=30)
    assert await store.get_json("tidal:queue:snapshot") == {"depth": 3}
    await redis.set("tidal:queue:snapshot", "[]")
    assert await store.get_json("tidal:queue:snapshot") is None


async def test_tenants_fixture_sanity() -> None:
    repo = MemoryTenantRepo()
    await repo.save(make_tenant())
    assert (await repo.get("tenant-1")).namespace == "tidal-u-u-1"