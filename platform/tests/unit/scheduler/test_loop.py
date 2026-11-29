"""S-09: scheduler cycle orchestration, phase isolation and leader safety."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
    MemorySnapshotStore,
)
from services.scheduler.loop import CycleReport, SchedulerLoop
from services.scheduler.ports import CapacitySnapshot, SchedulerRepos
from services.scheduler.status import QueueStatusService
from services.scheduler.watermark import WatermarkDecision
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
from tidal.models import HeadroomSnapshot, TaskState

TZ = ZoneInfo("Asia/Shanghai")
MORNING = datetime(2026, 11, 20, 7, 50, tzinfo=TZ)


class FakeLeader:
    def __init__(self, confirmations: list[bool] | None = None, is_leader: bool = True) -> None:
        self._confirmations = list(confirmations or [True])
        self._is_leader = is_leader
        self.renewals = 0
        self.released = 0
        self.fence = 11

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    async def try_acquire(self) -> bool:
        self._is_leader = True
        return True

    async def renew(self) -> bool:
        self.renewals += 1
        return self._is_leader

    async def confirm(self) -> bool:
        if not self._confirmations:
            return self._is_leader
        return self._confirmations.pop(0)

    async def release(self) -> None:
        self.released += 1
        self._is_leader = False


class FakeKueue:
    def __init__(self) -> None:
        self.applied = None
        self.calls: list[tuple[object, int]] = []
        self.desired_calls = 0

    def desired(self, decision, now=None):
        from services.scheduler.window_state import desired_cluster_queue

        self.desired_calls += 1
        return desired_cluster_queue(
            decision, night_cpu=20000, lend_limit=60000, now=now
        )

    async def reconcile(self, desired, *, fence):
        self.calls.append((desired, fence))
        self.applied = desired
        return True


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


class FakeMetrics:
    def __init__(self) -> None:
        self.cycles = 0
        self.errors = 0
        self.claimed = 0
        self.headroom: list[float] = []
        self.leader: list[bool] = []
        self.phases: list[str] = []

    def observe_cycle(self, seconds):
        self.cycles += 1

    def cycle_error(self):
        self.errors += 1

    def set_queue_claimed(self, count):
        self.claimed += count

    def set_headroom(self, value):
        self.headroom.append(value)

    def set_leader(self, value):
        self.leader.append(value)

    def set_phase(self, phase):
        self.phases.append(getattr(phase, "value", phase))

    def set_admission_batch(self, count):
        self.batch = count

    def set_queue_depth(self, tenant, depth):
        pass


class RaisingGateStore(MemoryGateStateStore):
    async def read(self):
        raise RuntimeError("redis down")


async def build_loop(
    *,
    tasks=None,
    queue=None,
    tenants=None,
    leader=None,
    kueue=None,
    gate_store=None,
    controller_phase=WindowPhase.OPEN,
    start_streak=1,
    launcher=None,
    status=None,
    preemption=None,
    consumer=None,
    stream=None,
    metrics=None,
    settings=None,
    watermark=None,
    quota_exclusions=None,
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
        phase=controller_phase,
        last_change=FIXED_NOW - timedelta(hours=1),
    )
    hyst = Hysteresis(
        theta_start=settings.theta_start,
        theta_stop=settings.theta_stop,
        stop_streak=1,
        start_streak=start_streak,
    )
    repos = SchedulerRepos(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        event_sink=MemoryEventSink(),
    )
    capacity = _Capacity()
    loop = SchedulerLoop(
        settings,
        reloader,
        repos,
        launcher or FakeLauncher(),
        kueue,
        gate_store or MemoryGateStateStore(),
        capacity,
        leader,
        None,
        metrics or FakeMetrics(),
        window_controller=controller,
        hysteresis=hyst,
        status_service=status,
        preemption=preemption,
        event_consumer=consumer,
        stream=stream,
        watermark=watermark,
        quota_exclusions=quota_exclusions,
    )
    return loop, tasks, queue, tenants, calendar


class _Capacity:
    def __init__(self) -> None:
        self.snapshot_value = CapacitySnapshot(
            node_count=10,
            allocatable_cpu=100.0,
            allocatable_mem_gb=200.0,
            agent_cpu_budget=100.0,
        )
        self.fail = False

    async def snapshot(self) -> CapacitySnapshot:
        if self.fail:
            raise RuntimeError("capacity unavailable")
        return self.snapshot_value


async def gate_snapshot(store: MemoryGateStateStore, ts=FIXED_NOW, headroom=0.6) -> None:
    await store.write(
        HeadroomSnapshot(
            ts=ts,
            margins={"ttft_p99_s": headroom},
            headroom=headroom,
            window_open=True,
            admittable=True,
        ),
        WindowPhase.OPEN,
    )


async def test_non_leader__no_writes() -> None:
    kueue = FakeKueue()
    launcher = FakeLauncher()
    loop, _, _, _, _ = await build_loop(
        leader=FakeLeader([False]), kueue=kueue, launcher=launcher
    )
    report = await loop.run_once(FIXED_NOW)
    assert isinstance(report, CycleReport)
    assert report.leader is False
    assert report.leadership_lost is True
    assert kueue.calls == []
    assert launcher.launched == []


async def test_missing_gate__stale_and_no_admission() -> None:
    loop, _, _, _, _ = await build_loop(gate_store=MemoryGateStateStore())
    report = await loop.run_once(FIXED_NOW)
    assert report.stale is True
    assert report.headroom == 0.0
    assert report.batch_size == 0
    assert report.dispatched == ()


async def test_stale_gate__fail_closed() -> None:
    store = MemoryGateStateStore()
    await gate_snapshot(store, ts=FIXED_NOW - timedelta(seconds=61))
    loop, _, _, _, _ = await build_loop(gate_store=store)
    report = await loop.run_once(FIXED_NOW)
    assert report.stale is True


async def test_open_window__admits_and_dispatches() -> None:
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    launcher = FakeLauncher()
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        launcher=launcher,
        kueue=FakeKueue(),
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.phase is WindowPhase.OPEN
    assert report.batch_size > 0
    assert report.dispatched == (task.id,)
    assert launcher.launched == [task.id]


class RecordingQueue(MemorySchedulerQueue):
    def __init__(self) -> None:
        super().__init__(clock=lambda: FIXED_NOW)
        self.exclusions: frozenset[str] | None = None

    async def dequeue_batch(
        self, limit: int, exclude_tenants: frozenset[str], *, lease_owner=None
    ):
        self.exclusions = exclude_tenants
        return await super().dequeue_batch(
            limit, exclude_tenants, lease_owner=lease_owner
        )


async def test_hierarchical_quota_excludes_tenant_from_admission() -> None:
    tasks = MemorySchedulerTaskStore()
    queue = RecordingQueue()
    tenants = MemoryTenantRepo()
    tenant = make_tenant(id="tenant-1", org_unit_id="dept")
    await tenants.save(tenant)
    task = make_task(
        tenant_id="tenant-1", state=TaskState.QUEUED, queued_at=FIXED_NOW
    )
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id, tenant_id="tenant-1"))
    store = MemoryGateStateStore()
    await gate_snapshot(store)

    seen: list[list] = []

    async def quota_exclusions(tenants_arg, now):  # noqa: ANN001, ANN202
        seen.append(list(tenants_arg))
        return frozenset({"tenant-1"})

    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        kueue=FakeKueue(),
        quota_exclusions=quota_exclusions,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.batch_size > 0
    assert seen and seen[0][0].id == "tenant-1"
    assert queue.exclusions == frozenset({"tenant-1"})
    assert report.dispatched == ()


async def test_paused_phase__no_admission() -> None:
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store, headroom=0.1)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        controller_phase=WindowPhase.PAUSED_BY_SLO,
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.phase is WindowPhase.PAUSED_BY_SLO
    assert report.dispatched == ()


async def test_phase_exception__other_phases_still_run() -> None:
    tasks = MemorySchedulerTaskStore()
    task = make_task(
        state=TaskState.QUEUED,
        deadline=FIXED_NOW - timedelta(seconds=1),
    )
    await tasks.save(task)
    metrics = FakeMetrics()
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        gate_store=RaisingGateStore(),
        metrics=metrics,
    )
    report = await loop.run_once(FIXED_NOW)
    assert "gate" in report.errors
    assert report.expired == (task.id,)
    assert metrics.errors >= 1


async def test_leader_lost_mid_cycle__aborts_remaining_writes() -> None:
    kueue = FakeKueue()
    loop, _, _, _, _ = await build_loop(
        leader=FakeLeader([True, False]), kueue=kueue
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.leadership_lost is True
    assert kueue.calls == []


async def test_kueue__reconcile_once_per_desired_change() -> None:
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    kueue = FakeKueue()
    loop, _, _, _, _ = await build_loop(gate_store=store, kueue=kueue)
    first = await loop.run_once(FIXED_NOW)
    assert first.kueue_applied is True
    assert len(kueue.calls) == 1
    second = await loop.run_once(FIXED_NOW + timedelta(seconds=5))
    assert second.kueue_applied is False
    assert len(kueue.calls) == 1


async def test_expiry__deadline_passed() -> None:
    tasks = MemorySchedulerTaskStore()
    task = make_task(state=TaskState.QUEUED, deadline=FIXED_NOW - timedelta(seconds=1))
    await tasks.save(task)
    loop, _, _, _, _ = await build_loop(tasks=tasks)
    report = await loop.run_once(FIXED_NOW)
    assert report.expired == (task.id,)
    assert (await tasks.get(task.id)).state is TaskState.EXPIRED


async def test_drain__signal_once_at_drain_boundary() -> None:
    tasks = MemorySchedulerTaskStore()
    task = make_task(
        id="a" * 32,
        state=TaskState.RUNNING,
        est_duration_s=3600,
        started_at=MORNING - timedelta(hours=1),
    )
    await tasks.save(task)
    launcher = FakeLauncher()
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        launcher=launcher,
        controller_phase=WindowPhase.OPEN,
    )
    report = await loop.run_once(MORNING)
    assert report.drained == (task.id,)
    assert launcher.drained == ["tidal-aaaaaaaa"]
    second = await loop.run_once(MORNING + timedelta(seconds=5))
    assert second.drained == ()
    assert len(launcher.drained) == 1


async def test_preemption_and_events_and_snapshot_hooks() -> None:
    class Preemption:
        def __init__(self):
            self.calls = 0

        async def compensate_timeouts(self, now):
            self.calls += 1
            return 2

    class Consumer:
        async def poll(self, stream, now, count=100):
            from services.scheduler.events import EventBatch

            return EventBatch(processed=3, applied=3)

    class Stream:
        pass

    status = QueueStatusService(
        MemorySchedulerQueue(clock=lambda: FIXED_NOW), MemorySnapshotStore()
    )
    preemption = Preemption()
    loop, _, _, _, _ = await build_loop(
        status=status,
        preemption=preemption,
        consumer=Consumer(),
        stream=Stream(),
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.preempted == 2
    assert report.events == 3
    assert await status.read_snapshot() is not None


async def test_capacity_failure__admission_skipped() -> None:
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(state=TaskState.QUEUED)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, queue=queue, tenants=tenants, gate_store=store
    )
    loop._capacity.fail = True  # type: ignore[attr-defined]
    report = await loop.run_once(FIXED_NOW)
    assert "capacity" in report.errors
    assert report.dispatched == ()


async def test_admission_counts_admitted_toward_tenant_quota() -> None:
    from tidal.models import TenantQuota

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(
        make_tenant(quota=TenantQuota(max_concurrent=20))
    )
    for index in range(19):
        await tasks.save(
            make_task(id=f"{index:032x}", state=TaskState.RUNNING)
        )
    await tasks.save(make_task(id=f"{19:032x}", state=TaskState.ADMITTED))
    queued = make_task(id=f"{20:032x}", state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(queued)
    await queue.enqueue(make_entry(task_id=queued.id))
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, queue=queue, tenants=tenants, gate_store=store
    )
    report = await loop.run_once(FIXED_NOW)
    assert report.dispatched == ()
    assert (await tasks.get(queued.id)).state is TaskState.QUEUED


async def test_expiry_finds_deadline_behind_first_list_page() -> None:
    tasks = MemorySchedulerTaskStore()
    for index in range(200):
        await tasks.save(
            make_task(id=f"{index:032x}", state=TaskState.QUEUED)
        )
    expired = make_task(
        id="f" * 32,
        state=TaskState.QUEUED,
        deadline=FIXED_NOW - timedelta(seconds=1),
        created_at=FIXED_NOW - timedelta(days=1),
        updated_at=FIXED_NOW - timedelta(days=1),
    )
    await tasks.save(expired)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, controller_phase=WindowPhase.PAUSED_BY_SLO
    )
    report = await loop.run_once(FIXED_NOW)
    assert expired.id in report.expired
    assert (await tasks.get(expired.id)).state is TaskState.EXPIRED


async def test_drain_scans_all_running_pages() -> None:
    tasks = MemorySchedulerTaskStore()
    for index in range(200):
        await tasks.save(
            make_task(
                id=f"{index:032x}",
                state=TaskState.RUNNING,
                est_duration_s=60,
                started_at=MORNING,
            )
        )
    long_task = make_task(
        id="f" * 32,
        state=TaskState.RUNNING,
        est_duration_s=3600,
        started_at=MORNING - timedelta(hours=1),
        created_at=MORNING - timedelta(hours=1),
        updated_at=MORNING - timedelta(hours=1),
    )
    await tasks.save(long_task)
    launcher = FakeLauncher()
    loop, _, _, _, _ = await build_loop(
        tasks=tasks, launcher=launcher, controller_phase=WindowPhase.OPEN
    )
    report = await loop.run_once(MORNING)
    assert long_task.id in report.drained
    assert len(report.drained) == 201


async def test_next_delay__drift_compensation() -> None:
    loop, _, _, _, _ = await build_loop()
    assert loop.next_delay(2.0) == 3.0
    assert loop.next_delay(7.0) == 0.0


async def test_run_forever__already_stopped__releases_lock() -> None:
    leader = FakeLeader()
    loop, _, _, _, _ = await build_loop(leader=leader)
    stop = asyncio.Event()
    stop.set()
    await loop.run_forever(stop)
    assert leader.released == 1


async def test_run_forever__renew_failure__skips_cycle() -> None:
    class LosingLeader(FakeLeader):
        async def renew(self) -> bool:
            self._is_leader = False
            return False

    leader = LosingLeader()
    metrics = FakeMetrics()
    loop, _, _, _, _ = await build_loop(leader=leader, metrics=metrics)
    stop = asyncio.Event()

    async def sleep(seconds: float) -> None:
        stop.set()

    loop._sleep = sleep  # type: ignore[attr-defined]
    await loop.run_forever(stop)
    assert metrics.cycles == 0
    assert metrics.leader[-1] is False

class FailingCalendarSource:
    async def get(self):
        raise RuntimeError("calendar load failed")


async def test_calendar_failure__aborts_cycle_safely() -> None:
    loop, _, _, _, _ = await build_loop()
    loop._calendar_source = FailingCalendarSource()  # type: ignore[attr-defined]
    report = await loop.run_once(FIXED_NOW)
    assert "calendar" in report.errors
    assert report.leadership_lost is False


async def test_defaults__no_injected_controller_or_hysteresis() -> None:
    from services.scheduler.loop import SchedulerLoop

    settings = TidalSettings()
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    calendar = TidalCalendar.default_2026()
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    repos = SchedulerRepos(
        tasks=tasks, queue=queue, tenants=tenants, event_sink=MemoryEventSink()
    )
    store = MemoryGateStateStore()
    await gate_snapshot(store)
    loop = SchedulerLoop(
        settings,
        reloader,
        repos,
        FakeLauncher(),
        None,
        store,
        _Capacity(),
        None,
        None,
        FakeMetrics(),
    )
    times = [
        FIXED_NOW + timedelta(seconds=601 * index) for index in range(5)
    ]
    reports = []
    for moment in times:
        await gate_snapshot(store, ts=moment)
        reports.append(await loop.run_once(moment))
    assert reports[0].phase is WindowPhase.PAUSED_BY_SLO
    assert reports[-1].phase is WindowPhase.OPEN
    assert loop._window_opened_at == times[-1]  # type: ignore[attr-defined]
    from services.scheduler.window_state import WindowDecision

    loop._track_window_open(  # type: ignore[attr-defined]
        WindowPhase.OPEN,
        WindowDecision(
            phase=WindowPhase.CLOSED,
            eligible=False,
            window_open=False,
            changed=True,
            reason="closed",
            next_transition_at=None,
            drain_at=None,
        ),
        FIXED_NOW,
    )
    assert loop._window_opened_at is None  # type: ignore[attr-defined]


async def test_sync_controller__calendar_swap_preserves_phase() -> None:
    from services.scheduler.loop import SchedulerLoop

    settings = TidalSettings()
    calendar = TidalCalendar.default_2026()
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    loop = SchedulerLoop(
        settings,
        reloader,
        SchedulerRepos(
            tasks=MemorySchedulerTaskStore(),
            queue=MemorySchedulerQueue(),
            tenants=MemoryTenantRepo(),
            event_sink=MemoryEventSink(),
        ),
        FakeLauncher(),
        None,
        MemoryGateStateStore(),
        _Capacity(),
        None,
        None,
        FakeMetrics(),
        window_controller=WindowController(
            calendar, settings, phase=WindowPhase.PAUSED_BY_SLO, last_change=FIXED_NOW
        ),
    )
    loop._sync_controller(TidalCalendar.default_2026())  # type: ignore[attr-defined]
    assert loop._controller is not None  # type: ignore[attr-defined]


async def test_now__sync_async_and_default() -> None:
    loop, _, _, _, _ = await build_loop()

    class SyncClock:
        def now(self):
            return FIXED_NOW

    class AsyncClock:
        async def now(self):
            return FIXED_NOW

    loop._clock = SyncClock()  # type: ignore[attr-defined]
    assert await loop._now() == FIXED_NOW  # type: ignore[attr-defined]
    loop._clock = AsyncClock()  # type: ignore[attr-defined]
    assert await loop._now() == FIXED_NOW  # type: ignore[attr-defined]
    loop._clock = None  # type: ignore[attr-defined]
    assert (await loop._now()).tzinfo is not None  # type: ignore[attr-defined]


async def test_wait__zero_delay_and_timeout() -> None:
    loop, _, _, _, _ = await build_loop()
    stop = asyncio.Event()
    await loop._wait(stop, 0.0)  # type: ignore[attr-defined]
    await loop._wait(stop, 0.01)  # type: ignore[attr-defined]


async def test_run_forever__cycle_error_is_isolated() -> None:
    loop, _, _, _, _ = await build_loop()
    metrics = loop._metrics  # type: ignore[attr-defined]
    stop = asyncio.Event()

    async def boom(now):
        raise RuntimeError("cycle failed")

    loop.run_once = boom  # type: ignore[method-assign]

    async def sleep(seconds: float) -> None:
        stop.set()

    loop._sleep = sleep  # type: ignore[attr-defined]
    await loop.run_forever(stop)
    assert metrics.errors == 1


async def test_run_forever__acquires_leadership_then_cycles() -> None:
    leader = FakeLeader(is_leader=False)
    metrics = FakeMetrics()
    loop, _, _, _, _ = await build_loop(leader=leader, metrics=metrics)
    stop = asyncio.Event()

    async def sleep(seconds: float) -> None:
        stop.set()

    loop._sleep = sleep  # type: ignore[attr-defined]
    await loop.run_forever(stop)
    assert metrics.cycles == 1
    assert metrics.leader[-1] is True


def test_next_window_start__open_and_closed() -> None:
    from services.scheduler.loop import next_window_start

    calendar = TidalCalendar.default_2026()
    assert next_window_start(calendar, FIXED_NOW) > FIXED_NOW
    morning = datetime(2026, 11, 20, 12, 0, tzinfo=TZ)
    assert next_window_start(calendar, morning) > morning

    class NoEnd:
        def is_open(self, now):
            return True

        def window_end(self, now):
            return None

    assert next_window_start(NoEnd(), FIXED_NOW) is None


class _StaticWatermark:
    """Deterministic watermark used by the calendar/watermark/headroom matrix."""

    def __init__(self, active: bool, usage: float = 0.1) -> None:
        self._active = active
        self._usage = usage

    def evaluate(self, usage: float) -> WatermarkDecision:
        return WatermarkDecision(self._active, min(usage, self._usage), False, "static")


async def _matrix_loop(active: bool, headroom: float, moment: datetime):
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: moment)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(
        state=TaskState.QUEUED,
        queued_at=moment,
        created_at=moment,
        updated_at=moment,
    )
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id, queued_at=moment))
    store = MemoryGateStateStore()
    await gate_snapshot(store, ts=moment, headroom=headroom)
    settings = TidalSettings(start_streak=1, min_state_s=0, ramp_up_s=0)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        controller_phase=WindowPhase.CLOSED,
        settings=settings,
        watermark=_StaticWatermark(active),
    )
    return task, await loop.run_once(moment)


DAYTIME = datetime(2026, 11, 20, 12, 0, tzinfo=TZ)


@pytest.mark.parametrize(
    ("calendar_open", "watermark_active", "headroom", "expect_open", "expect_dispatch"),
    [
        (False, False, 0.6, False, False),
        (False, True, 0.6, True, True),
        (False, True, 0.1, False, False),
        (True, False, 0.6, True, True),
        (True, True, 0.6, True, True),
        (True, False, 0.1, False, False),
    ],
)
async def test_window_admission_matrix__calendar_or_watermark_and_headroom(
    calendar_open: bool,
    watermark_active: bool,
    headroom: float,
    expect_open: bool,
    expect_dispatch: bool,
) -> None:
    moment = FIXED_NOW if calendar_open else DAYTIME
    task, report = await _matrix_loop(watermark_active, headroom, moment)
    assert (report.phase is WindowPhase.OPEN) is expect_open
    assert (task.id in report.dispatched) is expect_dispatch


async def test_watermark__four_low_cycles__opens_window_with_closed_calendar() -> None:
    from services.scheduler.watermark import WatermarkTrigger

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: DAYTIME)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = make_task(
        state=TaskState.QUEUED,
        queued_at=DAYTIME,
        created_at=DAYTIME,
        updated_at=DAYTIME,
    )
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id, queued_at=DAYTIME))
    store = MemoryGateStateStore()
    settings = TidalSettings(start_streak=1, min_state_s=0, ramp_up_s=0)
    loop, _, _, _, _ = await build_loop(
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        gate_store=store,
        controller_phase=WindowPhase.CLOSED,
        settings=settings,
        watermark=WatermarkTrigger(low=0.30, streak=4),
    )
    reports = []
    for index in range(5):
        moment = DAYTIME + timedelta(seconds=5 * index)
        await gate_snapshot(store, ts=moment, headroom=0.6)
        reports.append(await loop.run_once(moment))
    assert reports[2].phase is not WindowPhase.OPEN
    assert reports[3].phase is WindowPhase.OPEN
    assert task.id in reports[3].dispatched
