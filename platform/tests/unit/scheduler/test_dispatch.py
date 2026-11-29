"""S-04: dispatch transaction, launch rollback and drain candidate selection."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from services.scheduler.adapters.memory import (
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.dispatch import (
    Dispatcher,
    DispatchReport,
    select_drain_candidates,
)
from services.scheduler.ports import CapacitySnapshot
from tests.conftest import FIXED_NOW, EventCollector, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryEventSink, MemoryTenantRepo
from tidal.errors import UpstreamError
from tidal.models import TaskState


class FakeLauncher:
    def __init__(self, fail: bool = False, delay: float = 0.0) -> None:
        self.fail = fail
        self.delay = delay
        self.launched: list[str] = []
        self.cancelled: list[str] = []
        self.drained: list[str] = []

    async def launch(self, task, tenant) -> str:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise UpstreamError("k8s unavailable")
        self.launched.append(task.id)
        return f"tidal-{task.id[:8]}"

    async def cancel(self, job_name: str) -> None:
        self.cancelled.append(job_name)

    async def signal_drain(self, job_name: str) -> None:
        self.drained.append(job_name)


async def setup(task=None, entry=None):
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    task = task or make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(entry or make_entry(task_id=task.id))
    return tasks, queue, tenants


def dispatcher(tasks, queue, tenants, launcher, sink, **kwargs):
    return Dispatcher(
        tasks,
        queue,
        tenants,
        launcher,
        sink,
        max_attempts=kwargs.pop("max_attempts", 3),
        launch_timeout_s=kwargs.pop("launch_timeout_s", 10.0),
        launch_backoff_s=kwargs.pop("launch_backoff_s", 5.0),
        **kwargs,
    )


async def test_dispatch_success__admitted_launched_and_events() -> None:
    tasks, queue, tenants = await setup()
    launcher = FakeLauncher()
    sink = MemoryEventSink()
    report = await dispatcher(tasks, queue, tenants, launcher, sink).dispatch(
        [("a" * 32)], FIXED_NOW
    )
    assert isinstance(report, DispatchReport)
    assert report.admitted == ("a" * 32,)
    assert report.launched[("a" * 32)] == "tidal-aaaaaaaa"
    task = await tasks.get("a" * 32)
    assert task.state is TaskState.ADMITTED
    assert [e.to_state for e in sink.events] == [TaskState.ADMITTED]
    assert (await queue.depth())["__global__"] == 0


async def test_dispatch_launch_failure__rolled_back_with_backoff() -> None:
    tasks, queue, tenants = await setup()
    launcher = FakeLauncher(fail=True)
    sink = MemoryEventSink()
    report = await dispatcher(tasks, queue, tenants, launcher, sink).dispatch(
        [("a" * 32)], FIXED_NOW
    )
    assert report.rolled_back == ("a" * 32,)
    task = await tasks.get("a" * 32)
    assert task.state is TaskState.QUEUED
    assert task.attempts == 0
    entry = await queue.get("a" * 32)
    assert entry.run_after == FIXED_NOW + timedelta(seconds=5)
    assert [e.to_state for e in sink.events] == [TaskState.ADMITTED, TaskState.QUEUED]


async def test_dispatch_launch_timeout__rolled_back() -> None:
    tasks, queue, tenants = await setup()
    launcher = FakeLauncher(delay=10.0)
    sink = MemoryEventSink()
    report = await dispatcher(
        tasks, queue, tenants, launcher, sink, launch_timeout_s=0.01
    ).dispatch([("a" * 32)], FIXED_NOW)
    assert report.rolled_back == ("a" * 32,)
    assert (await tasks.get("a" * 32)).state is TaskState.QUEUED


async def test_dispatch_state_changed__skipped_without_launch() -> None:
    task = make_task(state=TaskState.RUNNING)
    tasks, queue, tenants = await setup(task=task)
    launcher = FakeLauncher()
    report = await dispatcher(tasks, queue, tenants, launcher, MemoryEventSink()).dispatch(
        [task.id], FIXED_NOW
    )
    assert report.skipped == (task.id,)
    assert launcher.launched == []


async def test_dispatch_attempts_exhausted__failed_without_launch() -> None:
    task = make_task(state=TaskState.QUEUED, attempts=3, max_attempts=3)
    tasks, queue, tenants = await setup(task=task)
    launcher = FakeLauncher()
    report = await dispatcher(tasks, queue, tenants, launcher, MemoryEventSink()).dispatch(
        [task.id], FIXED_NOW
    )
    assert report.failed == (task.id,)
    assert launcher.launched == []
    assert (await tasks.get(task.id)).state is TaskState.FAILED
    assert (await queue.depth())["__global__"] == 0


async def test_dispatch_deadline_passed__expired() -> None:
    task = make_task(
        state=TaskState.QUEUED,
        deadline=FIXED_NOW - timedelta(seconds=1),
    )
    tasks, queue, tenants = await setup(task=task)
    report = await dispatcher(
        tasks, queue, tenants, FakeLauncher(), MemoryEventSink()
    ).dispatch([task.id], FIXED_NOW)
    assert report.expired == (task.id,)
    assert (await tasks.get(task.id)).state is TaskState.EXPIRED


async def test_dispatch_insufficient_cpu_budget__skipped_and_requeued() -> None:
    tasks, queue, tenants = await setup()
    report = await dispatcher(
        tasks, queue, tenants, FakeLauncher(), MemoryEventSink()
    ).dispatch([("a" * 32)], FIXED_NOW, remaining_cpu=0.5)
    assert report.skipped == ("a" * 32,)
    assert await queue.position("a" * 32) == 1


async def test_dispatch_missing_tenant__skipped() -> None:
    task = make_task(state=TaskState.QUEUED, tenant_id="missing")
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await tasks.save(task)
    await queue.enqueue(make_entry(task_id=task.id, tenant_id="missing"))
    report = await dispatcher(
        tasks, queue, MemoryTenantRepo(), FakeLauncher(), MemoryEventSink()
    ).dispatch([task.id], FIXED_NOW)
    assert report.skipped == (task.id,)


async def test_requeue_unselected__preserves_entry_and_frees_claim() -> None:
    tasks, queue, tenants = await setup()
    other = make_task(id="b" * 32, state=TaskState.QUEUED)
    await tasks.save(other)
    await queue.enqueue(make_entry(task_id=other.id, enqueue_seq=1001))
    candidates = await queue.dequeue_batch(10, frozenset())
    disp = dispatcher(tasks, queue, tenants, FakeLauncher(), MemoryEventSink())
    assert await disp.requeue_unselected(candidates, {("a" * 32)}) == 1
    assert await queue.position(other.id) == 1
    assert (await queue.get(other.id)).enqueue_seq == 1001


def test_select_drain_candidates__filters_running_and_exclusions() -> None:
    long_task = make_task(
        id="a" * 32,
        state=TaskState.RUNNING,
        est_duration_s=3600,
        started_at=FIXED_NOW,
    )
    short_task = make_task(
        id="b" * 32,
        state=TaskState.RUNNING,
        est_duration_s=60,
        started_at=FIXED_NOW,
    )
    queued = make_task(id="c" * 32, state=TaskState.QUEUED, est_duration_s=3600)
    chosen = select_drain_candidates(
        [long_task, short_task, queued],
        now=FIXED_NOW,
        window_end=FIXED_NOW + timedelta(minutes=30),
        drain_lead=timedelta(minutes=15),
    )
    assert chosen == ("a" * 32,)
    assert (
        select_drain_candidates(
            [long_task],
            now=FIXED_NOW,
            window_end=FIXED_NOW + timedelta(minutes=30),
            drain_lead=timedelta(minutes=15),
            exclude=frozenset({"a" * 32}),
        )
        == ()
    )
    assert (
        select_drain_candidates(
            [long_task],
            now=FIXED_NOW,
            window_end=None,
            drain_lead=timedelta(minutes=15),
        )
        == ()
    )


class RecordingLeader:
    def __init__(self, *, renew_results: list[bool]) -> None:
        self._renew_results = list(renew_results)
        self._is_leader = True
        self.fence = 11
        self.owner = "node-a:boot-1"
        self.renewals = 0

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    async def renew(self) -> bool:
        self.renewals += 1
        result = self._renew_results.pop(0) if self._renew_results else True
        if not result:
            self._is_leader = False
        return result

    async def confirm(self) -> bool:
        return self._is_leader

    async def try_acquire(self) -> bool:
        return True

    async def release(self) -> None:
        self._is_leader = False


async def test_dispatch_renews_within_batch_and_stops_on_lease_loss() -> None:
    from services.scheduler.fence import FenceGuard

    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    ids = []
    for index in range(3):
        task = make_task(id=f"{index:032x}", state=TaskState.QUEUED, queued_at=FIXED_NOW)
        await tasks.save(task)
        await queue.enqueue(make_entry(task_id=task.id, enqueue_seq=1000 + index))
        ids.append(task.id)
    leader = RecordingLeader(renew_results=[False])
    guard = FenceGuard(leader, renew_every=2)
    launcher = FakeLauncher()
    report = await dispatcher(
        tasks, queue, tenants, launcher, MemoryEventSink(), fence=guard
    ).dispatch(ids, FIXED_NOW)
    assert report.leadership_lost is True
    assert report.admitted == (ids[0],)  # stopped immediately after loss
    assert len(launcher.launched) == 1
    assert leader.renewals == 1
    assert (await tasks.get(ids[1])).state is TaskState.QUEUED
    assert tasks.lease_owners[ids[0]] == guard.token


async def test_requeue_unselected_leaves_admitted_task_closed() -> None:
    tasks, queue, tenants = await setup()
    disp = dispatcher(tasks, queue, tenants, FakeLauncher(), MemoryEventSink())
    candidates = await queue.dequeue_batch(10, frozenset(), lease_owner="fence-1")
    report = await disp.dispatch([("a" * 32)], FIXED_NOW)
    assert report.admitted == ("a" * 32,)
    await disp.requeue_unselected(candidates, set(), lease_owner="fence-1")
    assert (await queue.depth())["__global__"] == 0


def test_capacity_snapshot_degraded_flag() -> None:
    assert CapacitySnapshot(1, 1.0, 1.0, 1.0, source="config_fallback").degraded
    assert not CapacitySnapshot(1, 1.0, 1.0, 1.0).degraded


def test_event_collector_fixture_sanity(event_collector: EventCollector) -> None:
    assert event_collector.events == []