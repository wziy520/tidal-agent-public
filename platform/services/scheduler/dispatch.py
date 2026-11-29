"""Admission dispatch: persist ADMITTED first, launch outside the transaction.

Spec 01 §3.1: the database transition is the durable commitment; the K8s
launch happens afterwards.  A failed or timed-out launch rolls back to QUEUED
with exponential backoff while preserving attempts (launch failures are
platform errors, not task retries).
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from services.scheduler.fence import FenceGuard
from services.scheduler.ports import DispatchQueueStore, SchedulerTaskStore
from tidal.errors import NotFound
from tidal.models import QueueEntry, Task, Tenant
from tidal.ports import EventSink, JobLauncher, TenantRepo
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

DEFAULT_LAUNCH_TIMEOUT_S = 10.0
DEFAULT_BACKOFF_S = 5.0
DEFAULT_BACKOFF_CAP_S = 300.0
MAX_BACKOFF_EXPONENT = 8

ADMITTED = "admitted"
ROLLED_BACK = "rolled_back"
FAILED = "failed"
SKIPPED = "skipped"
EXPIRED = "expired"


@dataclass(frozen=True)
class DispatchReport:
    admitted: tuple[str, ...] = ()
    rolled_back: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    expired: tuple[str, ...] = ()
    launched: dict[str, str] = field(default_factory=dict)
    leadership_lost: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.admitted or self.rolled_back or self.failed or self.expired)


@dataclass(frozen=True)
class _Outcome:
    kind: str
    task_id: str
    job_name: str | None = None
    cpu_used: float = 0.0


def launch_backoff_s(
    attempts: int, *, base_s: float = DEFAULT_BACKOFF_S, cap_s: float = DEFAULT_BACKOFF_CAP_S
) -> float:
    exponent = min(max(0, attempts), MAX_BACKOFF_EXPONENT)
    return min(cap_s, base_s * float(2**exponent))


class Dispatcher:
    def __init__(
        self,
        tasks: SchedulerTaskStore,
        queue: DispatchQueueStore,
        tenants: TenantRepo,
        launcher: JobLauncher,
        event_sink: EventSink,
        *,
        max_attempts: int = 3,
        launch_timeout_s: float = DEFAULT_LAUNCH_TIMEOUT_S,
        launch_backoff_s: float = DEFAULT_BACKOFF_S,
        backoff_cap_s: float = DEFAULT_BACKOFF_CAP_S,
        metrics: object | None = None,
        fence: FenceGuard | None = None,
    ) -> None:
        self._tasks = tasks
        self._queue = queue
        self._tenants = tenants
        self._launcher = launcher
        self._events = event_sink
        self._max_attempts = max_attempts
        self._launch_timeout_s = launch_timeout_s
        self._backoff_s = launch_backoff_s
        self._backoff_cap_s = backoff_cap_s
        self._metrics = metrics
        self._fence = fence

    @property
    def fence_token(self) -> str | None:
        return None if self._fence is None else self._fence.token

    async def dispatch(
        self,
        task_ids: Sequence[str],
        now: datetime,
        *,
        remaining_cpu: float | None = None,
        tenant_cache: Mapping[str, Tenant] | None = None,
    ) -> DispatchReport:
        budget = math.inf if remaining_cpu is None else max(0.0, float(remaining_cpu))
        cache: dict[str, Tenant] = dict(tenant_cache or {})
        buckets: dict[str, list[str]] = {
            ADMITTED: [],
            ROLLED_BACK: [],
            FAILED: [],
            SKIPPED: [],
            EXPIRED: [],
        }
        launched: dict[str, str] = {}
        lease_owner = self.fence_token
        for task_id in task_ids:
            if self._fence is not None and not await self._fence.before_launch():
                # Lease lost mid-batch: stop dispatching immediately.  Writes
                # already committed stay; the new leader takes over the rest.
                return DispatchReport(
                    admitted=tuple(buckets[ADMITTED]),
                    rolled_back=tuple(buckets[ROLLED_BACK]),
                    failed=tuple(buckets[FAILED]),
                    skipped=tuple(buckets[SKIPPED]),
                    expired=tuple(buckets[EXPIRED]),
                    launched=launched,
                    leadership_lost=True,
                )
            outcome = await self._dispatch_one(
                task_id, now, budget, cache, lease_owner
            )
            buckets[outcome.kind].append(outcome.task_id)
            if outcome.job_name is not None:
                launched[outcome.task_id] = outcome.job_name
            if outcome.cpu_used > 0 and math.isfinite(budget):
                budget = max(0.0, budget - outcome.cpu_used)
        return DispatchReport(
            admitted=tuple(buckets[ADMITTED]),
            rolled_back=tuple(buckets[ROLLED_BACK]),
            failed=tuple(buckets[FAILED]),
            skipped=tuple(buckets[SKIPPED]),
            expired=tuple(buckets[EXPIRED]),
            launched=launched,
        )

    async def _dispatch_one(
        self,
        task_id: str,
        now: datetime,
        budget: float,
        cache: dict[str, Tenant],
        lease_owner: str | None = None,
    ) -> _Outcome:
        task = await self._tasks.get(task_id)
        if task is None or task.state is not TaskState.QUEUED:
            return _Outcome(SKIPPED, task_id)
        if task.deadline is not None and task.deadline < now:
            return await self._expire(task, now, lease_owner)
        if task.attempts >= self._max_attempts:
            return await self._fail_attempts_exhausted(task, now, lease_owner)
        if task.est_cpu > budget:
            await self._queue.requeue_task(task_id, lease_owner=lease_owner)
            return _Outcome(SKIPPED, task_id)
        tenant = await self._tenant(task, cache)
        if tenant is None:
            await self._queue.requeue_task(task_id, lease_owner=lease_owner)
            return _Outcome(SKIPPED, task_id)
        admitted = await self._tasks.cas_transition(
            task_id,
            TaskState.QUEUED,
            TaskState.ADMITTED,
            now,
            reason="admitted",
            lease_owner=lease_owner,
        )
        if admitted is None:
            await self._queue.requeue_task(task_id, lease_owner=lease_owner)
            return _Outcome(SKIPPED, task_id)
        updated, event = admitted
        await self._publish(event)
        return await self._launch(updated, tenant, now, lease_owner)

    async def _launch(
        self,
        task: Task,
        tenant: Tenant,
        now: datetime,
        lease_owner: str | None = None,
    ) -> _Outcome:
        try:
            job_name = await asyncio.wait_for(
                self._launcher.launch(task, tenant), timeout=self._launch_timeout_s
            )
        except Exception as exc:
            logger.warning(
                "job launch failed",
                extra={"task_id": task.id, "tenant_id": task.tenant_id, "error": type(exc).__name__},
            )
            self._notify("launch_failure")
            await self._rollback(task.id, now, lease_owner)
            return _Outcome(ROLLED_BACK, task.id)
        await self._queue.complete(task.id, lease_owner=lease_owner)
        self._notify("launch_success")
        return _Outcome(ADMITTED, task.id, job_name=job_name, cpu_used=task.est_cpu)

    async def _rollback(
        self, task_id: str, now: datetime, lease_owner: str | None = None
    ) -> None:
        rolled = await self._tasks.cas_transition(
            task_id,
            TaskState.ADMITTED,
            TaskState.QUEUED,
            now,
            reason="launch_failed",
            lease_owner=lease_owner,
        )
        if rolled is None:
            # P2-12: the launch may have won the race (runner moved the task
            # to RUNNING).  Reopening the queue row here would admit a second
            # Job, so leave the row to the winner.
            return
        await self._publish(rolled[1])
        delay = launch_backoff_s(
            rolled[0].attempts,
            base_s=self._backoff_s,
            cap_s=self._backoff_cap_s,
        )
        await self._queue.requeue_task(
            task_id, run_after=now + timedelta(seconds=delay), lease_owner=lease_owner
        )

    async def _expire(
        self, task: Task, now: datetime, lease_owner: str | None = None
    ) -> _Outcome:
        result = await self._tasks.cas_transition(
            task.id,
            TaskState.QUEUED,
            TaskState.EXPIRED,
            now,
            reason="deadline_passed",
            lease_owner=lease_owner,
        )
        if result is None:
            return _Outcome(SKIPPED, task.id)
        await self._publish(result[1])
        await self._queue.complete(task.id, lease_owner=lease_owner)
        return _Outcome(EXPIRED, task.id)

    async def _fail_attempts_exhausted(
        self, task: Task, now: datetime, lease_owner: str | None = None
    ) -> _Outcome:
        claimed = await self._tasks.cas_transition(
            task.id,
            TaskState.QUEUED,
            TaskState.ADMITTED,
            now,
            reason="attempts_exhausted",
            lease_owner=lease_owner,
        )
        if claimed is None:
            return _Outcome(SKIPPED, task.id)
        await self._publish(claimed[1])
        failed = await self._tasks.cas_transition(
            task.id,
            TaskState.ADMITTED,
            TaskState.FAILED,
            now,
            reason="attempts_exhausted",
            lease_owner=lease_owner,
        )
        if failed is None:
            return _Outcome(SKIPPED, task.id)
        await self._publish(failed[1])
        await self._queue.complete(task.id, lease_owner=lease_owner)
        return _Outcome(FAILED, task.id)

    async def _tenant(self, task: Task, cache: dict[str, Tenant]) -> Tenant | None:
        tenant = cache.get(task.tenant_id)
        if tenant is None:
            tenant = await self._tenants.get(task.tenant_id)
            if tenant is not None:
                cache[task.tenant_id] = tenant
        return tenant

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

    async def requeue_unselected(
        self,
        entries: Sequence[QueueEntry],
        selected_ids: set[str],
        now: datetime | None = None,
        *,
        lease_owner: str | None = None,
    ) -> int:
        del now
        requeued = 0
        owner = lease_owner if lease_owner is not None else self.fence_token
        for entry in entries:
            if entry.task_id not in selected_ids:
                try:
                    await self._queue.requeue(entry, lease_owner=owner)
                except NotFound:
                    # The row was closed (ADMITTED) by a concurrent writer;
                    # the state guard refused to downgrade it, which is fine.
                    continue
                requeued += 1
        return requeued


def select_drain_candidates(
    tasks: Sequence[Task],
    *,
    now: datetime,
    window_end: datetime | None,
    drain_lead: timedelta,
    exclude: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Running tasks that cannot finish before the drain boundary."""

    if window_end is None:
        return ()
    deadline = window_end - drain_lead
    candidates = [
        task
        for task in tasks
        if task.state is TaskState.RUNNING
        and task.id not in exclude
        and now + timedelta(seconds=task.est_duration_s) > deadline
    ]
    candidates.sort(key=lambda t: (t.started_at or now, t.id))
    return tuple(task.id for task in candidates)