"""Regression tests for the scheduling audit fixes (P0-2/P1/P2/P3)."""

from __future__ import annotations

from types import SimpleNamespace

from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.dispatch import Dispatcher
from services.scheduler.loop_types import CycleState
from services.scheduler.window_state import WindowPhase
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tests.unit.scheduler.test_loop import (
    FakeLauncher,
    FakeMetrics,
    build_loop,
    gate_snapshot,
)
from tidal.adapters.memory import MemoryTenantRepo
from tidal.models import HeadroomSnapshot, TaskState, TenantQuota


async def test_reclaim_expired_runs_every_cycle() -> None:
    """P0-2: crashed/owner-lost CLAIMED rows are recovered every cycle."""

    class CountingQueue(MemorySchedulerQueue):
        def __init__(self) -> None:
            super().__init__(clock=lambda: FIXED_NOW)
            self.reclaims = 0

        async def reclaim_expired(self, now=None) -> int:  # noqa: ANN001
            self.reclaims += 1
            return 0

    queue = CountingQueue()
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    loop, _, _, _, _ = await build_loop(queue=queue, gate_store=store)
    await loop.run_once(FIXED_NOW)
    assert queue.reclaims == 1


async def test_admission_failure_requeues_claimed_rows() -> None:
    """P0-2: a mid-batch failure must not strand CLAIMED rows."""

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, queue=queue, tenants=tenants, gate_store=store
    )
    real = loop._dispatcher

    class BoomDispatcher:
        async def dispatch(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("selector exploded")

        async def requeue_unselected(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return await real.requeue_unselected(*args, **kwargs)

    loop._dispatcher = BoomDispatcher()  # type: ignore[assignment]
    report = await loop.run_once(FIXED_NOW)
    assert "admission" in report.errors
    assert queue._states[task.id] == "QUEUED"
    assert task.id not in queue._claims


async def test_tenant_remaining_concurrency_limits_single_cycle_picks() -> None:
    """P1-2: one free slot admits at most one task, not PER_TENANT_CAP."""

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    tenant = make_tenant(quota=TenantQuota(max_concurrent=2))
    await tenants.save(tenant)
    running = make_task(
        id="r" * 32,
        tenant_id=tenant.id,
        state=TaskState.RUNNING,
        started_at=FIXED_NOW,
    )
    await tasks.save(running)
    for index in range(3):
        task_id = f"q{index}" + "q" * 31
        task = make_task(
            id=task_id, tenant_id=tenant.id, state=TaskState.QUEUED, queued_at=FIXED_NOW
        )
        await tasks.save(task)
        await queue.enqueue(make_entry(task_id=task_id, tenant_id=tenant.id))
    launcher = FakeLauncher()
    store = MemoryGateStateStore()
    await gate_snapshot(store, headroom=0.9)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        launcher=launcher,
    )
    report = await loop.run_once(FIXED_NOW)
    assert len(launcher.launched) == 1, report


async def test_daily_token_quota_blocks_admission() -> None:
    """P1-8: daily hard quota from task aggregates gates admission."""

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    tenant = make_tenant(quota=TenantQuota(daily_tokens=10, max_concurrent=20))
    await tenants.save(tenant)
    await tasks.save(
        make_task(
            id="r" * 32,
            tenant_id=tenant.id,
            state=TaskState.RUNNING,
            tokens_used=10,
            updated_at=FIXED_NOW,
        )
    )
    queued_id = "q" * 32
    await tasks.save(
        make_task(
            id=queued_id,
            tenant_id=tenant.id,
            state=TaskState.QUEUED,
            queued_at=FIXED_NOW,
        )
    )
    await queue.enqueue(make_entry(task_id=queued_id, tenant_id=tenant.id))
    launcher = FakeLauncher()
    store = MemoryGateStateStore()
    await gate_snapshot(store, headroom=0.9)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        launcher=launcher,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == ()
    assert launcher.launched == []


async def test_gate_admittable_and_emergency_block_admission() -> None:
    """P1-3/P3-2: the watchdog decision (not a local recompute) is honoured."""

    async def _run(snapshot_admittable: bool, emergency: bool) -> list[str]:
        tasks = MemorySchedulerTaskStore()
        queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
        tenants = MemoryTenantRepo()
        await tenants.save(make_tenant())
        task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
        await tasks.save(task)
        await queue.enqueue(make_entry(task_id=task.id))
        store = MemoryGateStateStore()
        await store.write(
            HeadroomSnapshot(
                ts=FIXED_NOW,
                margins={"ttft_p99_s": 0.9},
                headroom=0.9,
                window_open=True,
                admittable=snapshot_admittable,
            ),
            WindowPhase.OPEN,
            emergency=emergency,
        )
        launcher = FakeLauncher()
        loop, _, _, _, _ = await build_loop(
            tasks=tasks,
            queue=queue,
            tenants=tenants,
            gate_store=store,
            launcher=launcher,
        )
        await loop.run_once(FIXED_NOW)
        return launcher.launched

    assert await _run(True, False) != []
    assert await _run(False, False) == []
    assert await _run(True, True) == []


async def test_drain_sets_clear_on_window_transition() -> None:
    """P2-1: drained bookkeeping is window-scoped, not append-only."""

    loop, _, _, _, _ = await build_loop()
    loop._drained.add("x")
    loop._band_drained.add("x")
    loop._track_window_open(
        WindowPhase.OPEN,
        SimpleNamespace(phase=WindowPhase.CLOSED),  # type: ignore[arg-type]
        FIXED_NOW,
    )
    assert loop._drained == set()
    assert loop._band_drained == set()

    loop._drained.add("y")
    loop._track_window_open(
        WindowPhase.OPEN,
        SimpleNamespace(phase=WindowPhase.OPEN),  # type: ignore[arg-type]
        FIXED_NOW,
    )
    assert loop._drained == {"y"}


async def test_policy_drain_is_tracked_by_preemption_executor() -> None:
    """P1-9: band/window drains get timeout compensation."""

    class TrackingPreemption:
        def __init__(self) -> None:
            self.tracked: list[str] = []

        def track(self, task_id: str, now) -> None:  # noqa: ANN001
            self.tracked.append(task_id)

    loop, _, _, _, _ = await build_loop()
    tracker = TrackingPreemption()
    loop._preemption = tracker
    state = CycleState()
    await loop._signal_drain(state, "task-1", set(), FIXED_NOW)
    assert tracker.tracked == ["task-1"]


async def test_admission_batch_metric_and_available_slots() -> None:
    """P3-3/P3-4: metrics report the real batch and remaining capacity."""

    from services.scheduler.policy_store import MemoryLiveStore

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store, headroom=0.9)
    metrics = FakeMetrics()
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, queue=queue, tenants=tenants, gate_store=store, metrics=metrics
    )
    live = MemoryLiveStore()
    loop._live_store = live
    await loop.run_once(FIXED_NOW)
    assert metrics.batch == 1
    payload = await live.read()
    assert payload is not None
    # One task was admitted, so one slot is consumed; the old code reported
# this cycle's batch size instead of the remaining capacity.
    assert payload["available_slots"] == payload["capacity_slots"] - 1


async def test_rollback_does_not_reopen_queue_when_cas_lost() -> None:
    """P2-12: a lost ADMITTED->QUEUED CAS must not reopen the queue row."""

    class NullStore:
        async def cas_transition(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

    class RecordingQueue:
        def __init__(self) -> None:
            self.requeues: list[str] = []

        async def requeue_task(self, task_id, **kwargs):  # noqa: ANN001, ANN003
            self.requeues.append(task_id)
            return True

    queue = RecordingQueue()
    dispatcher = Dispatcher(
        NullStore(),  # type: ignore[arg-type]
        queue,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    await dispatcher._rollback("task-1", FIXED_NOW)
    assert queue.requeues == []