"""Preemption victim selection and drain/cancel execution (US-010, S-06).

``tidal/preemption.py`` is not in the Wave-1 core; this module carries the
pure victim heuristic plus the service executor.  A drain is only signalled
once per task; the runner writes CHECKPOINTED and the executor compensates
tasks that do not exit within ``timeout_s`` by cancelling and requeueing them
for the next window.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from services.scheduler.ports import DispatchQueueStore, SchedulerTaskStore
from tidal.models import Task
from tidal.ports import EventSink, JobLauncher
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

DEFAULT_MIN_RUNTIME_S = 300
DEFAULT_PREEMPT_TIMEOUT_S = 120
DEFAULT_MAX_BATCH = 100
PAGE_SIZE = 200
MAX_PAGES = 25


@dataclass(frozen=True)
class PreemptionPlan:
    task_ids: tuple[str, ...]
    reason: str
    freed_slots: float
    capped: bool


@dataclass(frozen=True)
class PreemptionReport:
    signaled: tuple[str, ...] = ()
    cancelled: tuple[str, ...] = ()
    requeued: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


def job_name_for(task_id: str) -> str:
    return f"tidal-{task_id[:8]}"


def select_preemption_victims(
    tasks: Sequence[Task],
    *,
    need_slots: float,
    now: datetime,
    min_runtime_s: int = DEFAULT_MIN_RUNTIME_S,
    max_batch: int = DEFAULT_MAX_BATCH,
    emergency: bool = False,
    exclude: frozenset[str] = frozenset(),
    reason: str = "preemption",
) -> PreemptionPlan:
    """Pick victims: checkpointed first, then low priority / newest / large."""

    eligible: list[Task] = []
    for task in tasks:
        if task.state is not TaskState.RUNNING or task.id in exclude:
            continue
        runtime = (now - (task.started_at or now)).total_seconds()
        if runtime < min_runtime_s and not emergency:
            continue
        eligible.append(task)
    eligible.sort(
        key=lambda t: (
            0 if (t.checkpoint_step > 0 or t.checkpoint_uri) else 1,
            t.priority,
            t.started_at or now,
            -t.est_cpu,
            t.id,
        )
    )
    selected: list[str] = []
    freed = 0.0
    for task in eligible:
        if freed >= need_slots or len(selected) >= max_batch:
            break
        selected.append(task.id)
        freed += task.est_cpu
    return PreemptionPlan(
        task_ids=tuple(selected),
        reason=reason,
        freed_slots=freed,
        capped=len(selected) >= max_batch,
    )


class PreemptionExecutor:
    def __init__(
        self,
        tasks: SchedulerTaskStore,
        queue: DispatchQueueStore,
        launcher: JobLauncher,
        event_sink: EventSink,
        *,
        next_window_start: Callable[[datetime], datetime | None],
        min_runtime_s: int = DEFAULT_MIN_RUNTIME_S,
        timeout_s: int = DEFAULT_PREEMPT_TIMEOUT_S,
        max_batch: int = DEFAULT_MAX_BATCH,
        metrics: object | None = None,
    ) -> None:
        self._tasks = tasks
        self._queue = queue
        self._launcher = launcher
        self._events = event_sink
        self._next_window_start = next_window_start
        self._min_runtime_s = min_runtime_s
        self._timeout_s = timeout_s
        self._max_batch = max_batch
        self._metrics = metrics
        self._preempting: dict[str, datetime] = {}

    def is_tracking(self, task_id: str) -> bool:
        return task_id in self._preempting

    def track(self, task_id: str, now: datetime) -> None:
        """P1-9: track a drain issued outside ``execute`` (band/window drain)."""

        self._preempting.setdefault(task_id, now)

    async def execute(
        self, plan: PreemptionPlan, now: datetime
    ) -> PreemptionReport:
        signaled: list[str] = []
        skipped: list[str] = []
        for task_id in plan.task_ids:
            if task_id in self._preempting:
                continue
            task = await self._tasks.get(task_id)
            if task is None or task.state not in (
                TaskState.RUNNING,
                TaskState.CHECKPOINTED,
            ):
                skipped.append(task_id)
                continue
            try:
                await self._launcher.signal_drain(job_name_for(task_id))
            except Exception:
                logger.warning("signal_drain failed", extra={"task_id": task_id}, exc_info=True)
                self._notify("preemption_failure")
                skipped.append(task_id)
                continue
            self._preempting[task_id] = now
            signaled.append(task_id)
            self._notify("preemption_signaled", 1)
        return PreemptionReport(signaled=tuple(signaled), skipped=tuple(skipped))

    async def execute_emergency(
        self,
        need_slots: float,
        now: datetime,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> PreemptionReport:
        running = await self._running_tasks()
        plan = select_preemption_victims(
            running,
            need_slots=need_slots,
            now=now,
            min_runtime_s=self._min_runtime_s,
            max_batch=self._max_batch,
            emergency=True,
            exclude=exclude,
            reason="slo_emergency",
        )
        return await self.execute(plan, now)

    async def compensate_timeouts(self, now: datetime) -> int:
        requeued: list[str] = []
        for task_id, since in list(self._preempting.items()):
            if (now - since).total_seconds() < self._timeout_s:
                continue
            task = await self._tasks.get(task_id)
            if task is None or task.is_terminal or task.state is TaskState.QUEUED:
                # The task finished (or was already requeued) while draining;
                # stop tracking instead of leaking the entry forever.
                self._preempting.pop(task_id, None)
                continue
            try:
                await self._launcher.cancel(job_name_for(task_id))
            except Exception:
                logger.warning("preempt cancel failed", extra={"task_id": task_id}, exc_info=True)
                self._notify("preemption_cancel_failure")
                continue
            if not await self._preempt(task, now):
                continue
            if await self._requeue(task_id, now):
                requeued.append(task_id)
            self._preempting.pop(task_id, None)
        return len(requeued)

    async def _preempt(self, task: Task, now: datetime) -> bool:
        if task.state is TaskState.QUEUED:
            return True
        if task.state is TaskState.PREEMPTED:
            return True
        source = task.state
        if source not in (TaskState.RUNNING, TaskState.CHECKPOINTED):
            self._preempting.pop(task.id, None)
            return False
        result = await self._tasks.cas_transition(
            task.id, source, TaskState.PREEMPTED, now, reason="preempt_timeout"
        )
        if result is None:
            refreshed = await self._tasks.get(task.id)
            return refreshed is not None and refreshed.state is TaskState.PREEMPTED
        await self._publish(result[1])
        return True

    async def _requeue(self, task_id: str, now: datetime) -> bool:
        result = await self._tasks.cas_transition(
            task_id, TaskState.PREEMPTED, TaskState.QUEUED, now, reason="preempt_resume"
        )
        if result is None:
            return False
        await self._publish(result[1])
        run_after = self._next_window_start(now)
        requeued = await self._queue.requeue_task(task_id, run_after=run_after)
        self._notify("preemption_requeued", 1)
        return requeued

    async def _running_tasks(self) -> list[Task]:
        collected: list[Task] = []
        page = 1
        while page <= MAX_PAGES:
            batch, total = await self._tasks.list(
                None, TaskState.RUNNING, page, PAGE_SIZE
            )
            collected.extend(batch)
            if not batch or len(collected) >= total:
                break
            page += 1
        return collected

    async def _publish(self, event: object) -> None:
        try:
            await self._events.publish(event)  # type: ignore[arg-type]
        except Exception:
            logger.warning("event publish failed", exc_info=True)
            self._notify("event_publish_failure")

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder(*args)