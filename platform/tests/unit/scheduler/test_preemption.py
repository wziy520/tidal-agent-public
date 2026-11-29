"""S-06 / C-13: victim selection, drain signalling and timeout compensation."""

from __future__ import annotations

import contextlib
from datetime import timedelta

import pytest

from services.scheduler.adapters.memory import (
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.preemption import (
    PreemptionExecutor,
    PreemptionPlan,
    PreemptionReport,
    select_preemption_victims,
)
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryEventSink, MemoryTenantRepo
from tidal.errors import UpstreamError
from tidal.models import TaskState

NEXT_WINDOW = FIXED_NOW + timedelta(hours=23)


def running(task_id: str, **overrides):
    defaults = dict(
        id=task_id,
        state=TaskState.RUNNING,
        started_at=FIXED_NOW - timedelta(hours=1),
        est_cpu=2.0,
        priority=50,
    )
    defaults.update(overrides)
    return make_task(**defaults)


def test_select__checkpointed_task_first() -> None:
    plain = running("a" * 32)
    checkpointed = running("b" * 32, checkpoint_uri="s3://x", checkpoint_step=3)
    plan = select_preemption_victims([plain, checkpointed], need_slots=2, now=FIXED_NOW)
    assert isinstance(plan, PreemptionPlan)
    assert plan.task_ids[0] == "b" * 32


def test_select__minimum_runtime_skipped() -> None:
    young = running("a" * 32, started_at=FIXED_NOW - timedelta(seconds=60))
    plan = select_preemption_victims([young], need_slots=2, now=FIXED_NOW)
    assert plan.task_ids == ()
    emergency = select_preemption_victims(
        [young], need_slots=2, now=FIXED_NOW, emergency=True
    )
    assert emergency.task_ids == ("a" * 32,)


def test_select__stops_when_need_satisfied() -> None:
    tasks = [running("a" * 32), running("b" * 32), running("c" * 32)]
    plan = select_preemption_victims(tasks, need_slots=3, now=FIXED_NOW)
    assert plan.task_ids == ("a" * 32, "b" * 32)
    assert plan.freed_slots == pytest.approx(4.0)


def test_select__max_batch_capped() -> None:
    tasks = [running(f"{i:032x}") for i in range(5)]
    plan = select_preemption_victims(tasks, need_slots=100, now=FIXED_NOW, max_batch=2)
    assert len(plan.task_ids) == 2
    assert plan.capped is True


def test_select__exclude_and_non_running() -> None:
    tasks = [
        running("a" * 32),
        running("b" * 32),
        make_task(id="c" * 32, state=TaskState.QUEUED),
    ]
    plan = select_preemption_victims(
        tasks, need_slots=100, now=FIXED_NOW, exclude=frozenset({"a" * 32})
    )
    assert plan.task_ids == ("b" * 32,)


async def setup(*tasks):
    task_store = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenant_repo = MemoryTenantRepo()
    await tenant_repo.save(make_tenant())
    for task in tasks:
        await task_store.save(task)
        with contextlib.suppress(Exception):
            await queue.enqueue(make_entry(task_id=task.id, tenant_id=task.tenant_id))
    return task_store, queue, tenant_repo


class FakeLauncher:
    def __init__(self, fail_cancel: bool = False, fail_drain: bool = False) -> None:
        self.fail_cancel = fail_cancel
        self.fail_drain = fail_drain
        self.drained: list[str] = []
        self.cancelled: list[str] = []

    async def launch(self, task, tenant) -> str:
        return f"tidal-{task.id[:8]}"

    async def cancel(self, job_name: str) -> None:
        if self.fail_cancel:
            raise UpstreamError("cancel failed")
        self.cancelled.append(job_name)

    async def signal_drain(self, job_name: str) -> None:
        if self.fail_drain:
            raise UpstreamError("drain failed")
        self.drained.append(job_name)


def executor(tasks, queue, launcher, sink, **kwargs):
    return PreemptionExecutor(
        tasks,
        queue,
        launcher,
        sink,
        next_window_start=kwargs.pop("next_window_start", lambda now: NEXT_WINDOW),
        min_runtime_s=kwargs.pop("min_runtime_s", 300),
        timeout_s=kwargs.pop("timeout_s", 120),
        max_batch=kwargs.pop("max_batch", 100),
    )


async def test_execute__signals_each_victim_once() -> None:
    tasks, queue, _ = await setup(running("a" * 32), running("b" * 32))
    launcher = FakeLauncher()
    sink = MemoryEventSink()
    ex = executor(tasks, queue, launcher, sink)
    plan = PreemptionPlan(("a" * 32, "b" * 32), "window_drain", 4.0, False)
    report = await ex.execute(plan, FIXED_NOW)
    assert isinstance(report, PreemptionReport)
    assert report.signaled == ("a" * 32, "b" * 32)
    assert launcher.drained == ["tidal-aaaaaaaa", "tidal-bbbbbbbb"]
    second = await ex.execute(plan, FIXED_NOW + timedelta(seconds=5))
    assert second.signaled == ()
    assert len(launcher.drained) == 2


async def test_execute__drain_failure__not_tracked() -> None:
    tasks, queue, _ = await setup(running("a" * 32))
    launcher = FakeLauncher(fail_drain=True)
    ex = executor(tasks, queue, launcher, MemoryEventSink())
    plan = PreemptionPlan(("a" * 32,), "window_drain", 2.0, False)
    report = await ex.execute(plan, FIXED_NOW)
    assert report.signaled == ()
    assert ex.is_tracking("a" * 32) is False


async def test_compensate__timeout__cancel_then_preempted_requeued() -> None:
    task = running("a" * 32)
    tasks, queue, _ = await setup(task)
    launcher = FakeLauncher()
    sink = MemoryEventSink()
    ex = executor(tasks, queue, launcher, sink)
    await ex.execute(PreemptionPlan((task.id,), "window_drain", 2.0, False), FIXED_NOW)
    assert await ex.compensate_timeouts(FIXED_NOW + timedelta(seconds=121)) == 1
    assert launcher.cancelled == ["tidal-aaaaaaaa"]
    stored = await tasks.get(task.id)
    assert stored.state is TaskState.QUEUED
    entry = await queue.get(task.id)
    assert entry.run_after == NEXT_WINDOW
    transitions = [(e.from_state, e.to_state) for e in sink.events]
    assert (TaskState.RUNNING, TaskState.PREEMPTED) in transitions
    assert (TaskState.PREEMPTED, TaskState.QUEUED) in transitions
    assert ex.is_tracking(task.id) is False


async def test_compensate__inside_timeout__noop() -> None:
    tasks, queue, _ = await setup(running("a" * 32))
    ex = executor(tasks, queue, FakeLauncher(), MemoryEventSink())
    await ex.execute(PreemptionPlan(("a" * 32,), "window_drain", 2.0, False), FIXED_NOW)
    assert await ex.compensate_timeouts(FIXED_NOW + timedelta(seconds=119)) == 0
    assert ex.is_tracking("a" * 32) is True


async def test_compensate__cancel_failure__keeps_running_and_retries() -> None:
    task = running("a" * 32)
    tasks, queue, _ = await setup(task)
    ex = executor(tasks, queue, FakeLauncher(fail_cancel=True), MemoryEventSink())
    await ex.execute(PreemptionPlan((task.id,), "window_drain", 2.0, False), FIXED_NOW)
    assert await ex.compensate_timeouts(FIXED_NOW + timedelta(seconds=121)) == 0
    assert (await tasks.get(task.id)).state is TaskState.RUNNING
    assert ex.is_tracking(task.id) is True


async def test_compensate__checkpointed_task__preempted_via_checkpointed_edge() -> None:
    task = running("a" * 32)
    tasks, queue, _ = await setup(task)
    await tasks.cas_transition(
        task.id, TaskState.RUNNING, TaskState.CHECKPOINTED, FIXED_NOW, reason="checkpoint"
    )
    ex = executor(tasks, queue, FakeLauncher(), MemoryEventSink())
    await ex.execute(PreemptionPlan((task.id,), "window_drain", 2.0, False), FIXED_NOW)
    assert await ex.compensate_timeouts(FIXED_NOW + timedelta(seconds=121)) == 1
    assert (await tasks.get(task.id)).state is TaskState.QUEUED


async def test_execute_emergency__selects_running_with_emergency_bypass() -> None:
    young = running(
        "a" * 32, started_at=FIXED_NOW - timedelta(seconds=30), est_cpu=5.0
    )
    old = running("b" * 32, est_cpu=1.0)
    tasks, queue, _ = await setup(young, old)
    launcher = FakeLauncher()
    ex = executor(tasks, queue, launcher, MemoryEventSink(), max_batch=2)
    report = await ex.execute_emergency(1.0, FIXED_NOW)
    assert len(report.signaled) == 1
    assert launcher.drained


async def test_execute__missing_task__skipped() -> None:
    tasks, queue, _ = await setup()
    ex = executor(tasks, queue, FakeLauncher(), MemoryEventSink())
    report = await ex.execute(PreemptionPlan(("f" * 32,), "x", 1.0, False), FIXED_NOW)
    assert report.signaled == ()