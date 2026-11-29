"""E7a: scheduler hot-loads the policy and applies bands, volume caps, pause."""

from __future__ import annotations

from datetime import timedelta

from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.loop import SchedulerLoop
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from services.scheduler.ports import CapacitySnapshot, SchedulerRepos
from services.scheduler.window_state import (
    CalendarReloader,
    StaticCalendarSource,
    WindowController,
    WindowPhase,
)
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryEventSink, MemoryTenantRepo
from tidal.calendar import TidalCalendar
from tidal.config import TidalSettings
from tidal.headroom import Hysteresis
from tidal.models import HeadroomSnapshot, TenantQuota
from tidal.scheduling_policy import PriorityBand, SchedulingPolicy, default_policy
from tidal.statemachine import TaskState


class FakeLeader:
    fence = 7

    def __init__(self) -> None:
        self.is_leader = True

    async def try_acquire(self) -> bool:
        self.is_leader = True
        return True

    async def renew(self) -> bool:
        return True

    async def confirm(self) -> bool:
        return True

    async def release(self) -> None:
        self.is_leader = False


class FakeLauncher:
    def __init__(self) -> None:
        self.launched: list[str] = []
        self.drained: list[str] = []

    async def launch(self, task, tenant) -> str:
        self.launched.append(task.id)
        return f"tidal-{task.id[:8]}"

    async def cancel(self, job_name: str) -> None:
        return None

    async def signal_drain(self, job_name: str) -> None:
        self.drained.append(job_name)


class Capacity:
    def __init__(self, node_count: int = 10, cpu: float = 100.0) -> None:
        self.snapshot_value = CapacitySnapshot(
            node_count=node_count,
            allocatable_cpu=cpu,
            allocatable_mem_gb=200.0,
            agent_cpu_budget=cpu,
        )

    async def snapshot(self) -> CapacitySnapshot:
        return self.snapshot_value


async def gate(store: MemoryGateStateStore, *, headroom: float = 0.6) -> None:
    await store.write(
        HeadroomSnapshot(
            ts=FIXED_NOW,
            margins={"ttft_p99_s": headroom},
            headroom=headroom,
            window_open=True,
            admittable=True,
        ),
        WindowPhase.OPEN,
    )


async def build_loop(
    *,
    tasks=None,
    queue=None,
    tenants=None,
    launcher=None,
    policy_store=None,
    live_store=None,
    capacity=None,
    gate_store=None,
    settings=None,
):
    settings = settings or TidalSettings()
    tasks = tasks or MemorySchedulerTaskStore()
    queue = queue or MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = tenants or MemoryTenantRepo()
    calendar = TidalCalendar.default_2026()
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    controller = WindowController(
        calendar,
        settings,
        phase=WindowPhase.OPEN,
        last_change=FIXED_NOW - timedelta(hours=1),
    )
    hyst = Hysteresis(
        theta_start=settings.theta_start,
        theta_stop=settings.theta_stop,
        stop_streak=1,
        start_streak=1,
    )
    loop = SchedulerLoop(
        settings,
        reloader,
        SchedulerRepos(
            tasks=tasks,
            queue=queue,
            tenants=tenants,
            event_sink=MemoryEventSink(),
        ),
        launcher or FakeLauncher(),
        None,
        gate_store or MemoryGateStateStore(),
        capacity or Capacity(),
        FakeLeader(),
        None,
        None,
        window_controller=controller,
        hysteresis=hyst,
        policy_store=policy_store,
        live_store=live_store,
    )
    return loop, tasks, queue, tenants


async def seed_queued(tasks, queue, tenant_id="tenant-1", **overrides):
    task = make_task(tenant_id=tenant_id, state=TaskState.QUEUED, **overrides)
    await tasks.save(task)
    await queue.enqueue(
        make_entry(
            task_id=task.id,
            tenant_id=tenant_id,
            priority=task.priority,
            queued_at=FIXED_NOW,
        )
    )
    return task


def policy_with(**volume_overrides) -> SchedulingPolicy:
    policy = default_policy(now=FIXED_NOW)
    return policy.model_copy(
        update={"volume": policy.volume.model_copy(update=volume_overrides)}
    )


async def test_policy__global_pause_blocks_admission() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    await seed_queued(tasks, queue)
    policy_store = MemoryPolicyStore()
    await policy_store.save(
        policy_with(global_paused=True, drain_on_pause=False)
    )
    launcher = FakeLauncher()
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        launcher=launcher,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == ()
    assert launcher.launched == []


async def test_policy__tenant_pause_skips_only_that_tenant() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant(id="t1", owner_uid="u1"))
    await tenants.save(make_tenant(id="t2", owner_uid="u2", namespace="tidal-u-u-2"))
    paused = await seed_queued(tasks, queue, tenant_id="t1")
    allowed = await seed_queued(
        tasks, queue, tenant_id="t2", id="b" * 32, owner_uid="u2"
    )
    policy_store = MemoryPolicyStore()
    await policy_store.save(policy_with(paused_tenants=("t1",)))
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == (allowed.id,)
    assert paused.id not in report.dispatched


async def test_policy__admission_rate_caps_batch() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    for index in range(6):
        await seed_queued(
            tasks, queue, id=f"{index:032d}", enqueue_seq=1000 + index
        )
    policy_store = MemoryPolicyStore()
    await policy_store.save(policy_with(admission_rate_per_cycle=2))
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert len(report.dispatched) == 2
    assert report.batch_size == 2


async def test_policy__global_concurrency_cap_subtracts_running() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    for index in range(2):
        await tasks.save(
            make_task(
                id=f"r{index:031d}",
                tenant_id="tenant-1",
                state=TaskState.RUNNING,
                started_at=FIXED_NOW - timedelta(minutes=10),
            )
        )
    await seed_queued(tasks, queue)
    policy_store = MemoryPolicyStore()
    await policy_store.save(
        policy_with(global_concurrency_cap=3, admission_rate_per_cycle=100)
    )
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert len(report.dispatched) == 1


async def test_policy__headroom_and_density_limit_slots() -> None:
    store = MemoryGateStateStore()
    await gate(store, headroom=0.6)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    for index in range(20):
        await seed_queued(
            tasks, queue, id=f"{index:032d}", enqueue_seq=1000 + index
        )
    policy_store = MemoryPolicyStore()
    await policy_store.save(
        policy_with(density_cap_per_node=5, admission_rate_per_cycle=1000, batch_max=1000)
    )
    # 2 nodes x 5 density = 10 capacity slots; headroom 0.6 -> 6 slots.
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
        capacity=Capacity(node_count=2, cpu=40.0),
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.batch_size == 6
    assert len(report.dispatched) == 6


async def test_policy__per_tenant_max_concurrent_override() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(
        make_tenant(id="t1", owner_uid="u1", quota=TenantQuota(max_concurrent=20))
    )
    await tenants.save(
        make_tenant(
            id="t2",
            owner_uid="u2",
            namespace="tidal-u-u-2",
            quota=TenantQuota(max_concurrent=20),
        )
    )
    # t1 already has one active task while its policy cap is 1.
    await tasks.save(
        make_task(
            id="r" * 32,
            tenant_id="t1",
            state=TaskState.RUNNING,
            started_at=FIXED_NOW - timedelta(minutes=10),
        )
    )
    blocked = await seed_queued(tasks, queue, tenant_id="t1")
    allowed = await seed_queued(
        tasks, queue, tenant_id="t2", id="b" * 32, owner_uid="u2"
    )
    policy_store = MemoryPolicyStore()
    policy = policy_with(
        per_tenant_overrides={"t1": _tenant_volume(max_concurrent=1)}
    )
    await policy_store.save(policy)
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == (allowed.id,)
    assert blocked.id not in report.dispatched


def _tenant_volume(**overrides):
    from tidal.scheduling_policy import TenantVolume

    return TenantVolume(**overrides)


async def test_policy__per_tenant_rate_caps_picks() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant(id="t1", owner_uid="u1"))
    await tenants.save(
        make_tenant(id="t2", owner_uid="u2", namespace="tidal-u-u-2")
    )
    for index in range(4):
        await seed_queued(
            tasks, queue, tenant_id="t1", id=f"a{index:031d}", enqueue_seq=1000 + index
        )
    for index in range(2):
        await seed_queued(
            tasks,
            queue,
            tenant_id="t2",
            id=f"b{index:031d}",
            owner_uid="u2",
            enqueue_seq=2000 + index,
        )
    policy_store = MemoryPolicyStore()
    await policy_store.save(
        policy_with(
            per_tenant_overrides={"t1": _tenant_volume(rate_per_cycle=1)}
        )
    )
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    by_tenant = {
        task_id: tenant
        for task_id, tenant in [
            (task_id, "t1" if task_id.startswith("a") else "t2")
            for task_id in report.dispatched
        ]
    }
    assert sum(1 for tenant in by_tenant.values() if tenant == "t1") == 1
    assert len(report.dispatched) > 1  # other tenants still progress


async def test_policy__band_weight_changes_admission_order() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant(id="t1", owner_uid="u1"))
    await tenants.save(
        make_tenant(id="t2", owner_uid="u2", namespace="tidal-u-u-2")
    )
    p0 = await seed_queued(
        tasks, queue, tenant_id="t2", id="p" * 32, owner_uid="u2", priority=95
    )
    await seed_queued(
        tasks, queue, tenant_id="t1", id="q" * 32, priority=60
    )
    policy_store = MemoryPolicyStore()
    await policy_store.save(policy_with(admission_rate_per_cycle=1))
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == (p0.id,)


async def test_policy__hot_reload_version_changes_limits() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    for index in range(6):
        await seed_queued(
            tasks, queue, id=f"{index:032d}", enqueue_seq=1000 + index
        )
    policy_store = MemoryPolicyStore()
    v1 = policy_with(admission_rate_per_cycle=1)
    await policy_store.save(v1)
    live = MemoryLiveStore()
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
        live_store=live,
    )
    first = await loop.run_once(FIXED_NOW)
    assert len(first.dispatched) == 1
    snapshot = await live.read()
    assert snapshot is not None
    assert snapshot["policy_version"] == 1

    v2 = v1.apply_draft(
        v1.to_draft().model_copy(
            update={"volume": v1.volume.model_copy(update={"admission_rate_per_cycle": 5})}
        ),
        actor="admin",
        now=FIXED_NOW + timedelta(seconds=1),
    )
    await policy_store.save(v2)
    second = await loop.run_once(FIXED_NOW + timedelta(seconds=5))
    assert len(second.dispatched) == 5
    snapshot = await live.read()
    assert snapshot is not None
    assert snapshot["policy_version"] == 2


async def test_policy__shadow_mode_does_not_enforce_limits() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    for index in range(5):
        await seed_queued(
            tasks, queue, id=f"{index:032d}", enqueue_seq=1000 + index
        )
    policy_store = MemoryPolicyStore()
    shadow = policy_with(admission_rate_per_cycle=1).model_copy(
        update={"mode": "shadow"}
    )
    await policy_store.save(shadow)
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
    )
    report = await loop.run_once(FIXED_NOW)
    assert len(report.dispatched) == 5


async def test_policy__high_band_preempts_lower_band() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    low = make_task(
        id="l" * 32,
        tenant_id="tenant-1",
        state=TaskState.RUNNING,
        priority=10,
        started_at=FIXED_NOW - timedelta(hours=1),
    )
    await tasks.save(low)
    high = await seed_queued(
        tasks, queue, id="h" * 32, priority=95, enqueue_seq=5000
    )
    policy = SchedulingPolicy(
        priority_bands=(
            PriorityBand(name="P0", weight=100.0, match={"priority_min": 90}, preempt_lower=True),
            PriorityBand(name="P2", weight=10.0, match={}),
        ),
        task_type_defaults={},
        volume=default_policy(now=FIXED_NOW).volume.model_copy(
            update={"global_concurrency_cap": 1}
        ),
    )
    policy_store = MemoryPolicyStore()
    await policy_store.save(policy)
    launcher = FakeLauncher()
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        launcher=launcher,
        policy_store=policy_store,
        gate_store=store,
    )
    await loop.run_once(FIXED_NOW)
    assert f"tidal-{low.id[:8]}" in launcher.drained
    assert f"tidal-{high.id[:8]}" not in launcher.drained


async def test_policy__drain_on_pause_signals_running_tasks() -> None:
    store = MemoryGateStateStore()
    await gate(store)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    running = make_task(
        id="r" * 32,
        tenant_id="tenant-1",
        state=TaskState.RUNNING,
        started_at=FIXED_NOW - timedelta(hours=1),
    )
    await tasks.save(running)
    policy_store = MemoryPolicyStore()
    await policy_store.save(
        policy_with(global_paused=True, drain_on_pause=True)
    )
    launcher = FakeLauncher()
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        launcher=launcher,
        policy_store=policy_store,
        gate_store=store,
    )
    await loop.run_once(FIXED_NOW)
    assert f"tidal-{running.id[:8]}" in launcher.drained


async def test_policy__live_snapshot_reports_values() -> None:
    store = MemoryGateStateStore()
    await gate(store, headroom=0.5)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    await tasks.save(
        make_task(
            id="r" * 32,
            tenant_id="tenant-1",
            state=TaskState.RUNNING,
            started_at=FIXED_NOW - timedelta(minutes=5),
        )
    )
    await seed_queued(tasks, queue)
    policy_store = MemoryPolicyStore()
    await policy_store.save(policy_with(admission_rate_per_cycle=3))
    live = MemoryLiveStore()
    loop, *_ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        policy_store=policy_store,
        gate_store=store,
        live_store=live,
    )
    await loop.run_once(FIXED_NOW)
    snapshot = await live.read()
    assert snapshot is not None
    assert snapshot["running"] >= 1
    assert snapshot["queue_depth"] >= 0
    assert snapshot["headroom"] == 0.5
    assert snapshot["per_tenant_running"]["tenant-1"] == 1
    assert snapshot["paused"] is False
    assert snapshot["paused_tenants"] == []
    assert snapshot["phase"] == "open"
    assert snapshot["policy_version"] == 1