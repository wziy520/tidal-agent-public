"""Job event -> Task state machine reconciliation (spec 02 section 2.3).

All K8s observations are reduced to a pure :class:`TerminalPlan` first, then a
single short transaction applies the legal transition chain.  Illegal
transitions raise :class:`InvalidTransition` and nothing is written.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from services.runner import metrics
from services.runner.artifacts import ArtifactCollection, ArtifactCollector
from services.runner.decisions import (  # noqa: F401 - re-exported for tests
    CHECKPOINTED,
    FAILED,
    ORPHAN_EXIT,
    PREEMPTED,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    TerminalPlan,
    decide_terminal,
    extract_exit_code,
    failed_reason,
    is_complete,
    is_disrupted,
    is_failed,
)
from services.runner.models import RunMetadata
from services.runner.retry import RetryPolicy, RngLike, default_rng
from services.runner.sandbox import SandboxUnavailable
from tidal.models import Task, TaskEvent, Tenant
from tidal.statemachine import TaskState

__all__ = [
    "LaunchResult",
    "ReconcileOutcome",
    "TaskReconciler",
    "TerminalHook",
    "TerminalPlan",
    "decide_terminal",
    "extract_exit_code",
]

logger = logging.getLogger(__name__)
TerminalHook = Callable[[Task], Awaitable[None]]


@dataclass(frozen=True)
class LaunchResult:
    task: Task
    job_name: str | None = None
    requeued_reason: str | None = None


@dataclass(frozen=True)
class ReconcileOutcome:
    task: Task
    events: tuple[TaskEvent, ...] = ()
    plan: TerminalPlan | None = None
    job_name: str | None = None


class GatewayLike(Protocol):
    async def list_pods_by_job(
        self, namespace: str, job_name: str
    ) -> list[dict[str, Any]]: ...

    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None: ...


class TaskRepoLike(Protocol):
    async def get(self, task_id: str) -> Task | None: ...

    async def save(self, task: Task) -> None: ...


class EventSinkLike(Protocol):
    async def publish(self, event: TaskEvent) -> None: ...


class MetaRepoLike(Protocol):
    async def get(self, task_id: str) -> RunMetadata | None: ...

    async def save(self, meta: RunMetadata) -> None: ...


class LauncherLike(Protocol):
    async def launch(self, task: Task, tenant: Tenant) -> str: ...


class TaskReconciler:
    def __init__(
        self,
        gateway: GatewayLike,
        task_repo: TaskRepoLike,
        event_sink: EventSinkLike,
        meta_repo: MetaRepoLike,
        launcher: LauncherLike,
        collector: ArtifactCollector,
        retry_policy: RetryPolicy,
        *,
        clock: Callable[[], datetime] | None = None,
        rng_factory: Callable[[], RngLike] = default_rng,
        max_preemptions: int = 10,
        terminal_hook: TerminalHook | None = None,
        attempt_hook: TerminalHook | None = None,
        workflow_runner: Any = None,
        workflow_catalog: Any = None,
    ) -> None:
        self._gateway = gateway
        self._task_repo = task_repo
        self._events = event_sink
        self._meta = meta_repo
        self._launcher = launcher
        self._collector = collector
        self._retry = retry_policy
        self._clock = clock or (lambda: datetime.now(UTC))
        self._rng_factory = rng_factory
        self._max_preemptions = max_preemptions
        self._terminal_hook = terminal_hook
        self._attempt_hook = attempt_hook
        self._workflow_runner = workflow_runner
        self._workflow_catalog = workflow_catalog
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, task_id: str) -> asyncio.Lock:
        return self._locks.setdefault(task_id, asyncio.Lock())

    def _now(self, task: Task) -> datetime:
        return max(self._clock(), task.updated_at)

    async def launch_task(self, task: Task, tenant: Tenant) -> LaunchResult:
        try:
            name = await self._launcher.launch(task, tenant)
            return LaunchResult(task=task, job_name=name)
        except SandboxUnavailable as exc:
            now = self._now(task)
            updated, event = task.transition(
                QUEUED,
                now,
                f"sandbox_unavailable:{exc.reason}",
                actor="system:runner",
            )
            await self._task_repo.save(updated)
            await self._events.publish(event)
            metrics.SANDBOX_UNAVAILABLE.labels(reason=exc.reason).inc()
            return LaunchResult(task=updated, requeued_reason=exc.reason)

    async def on_job_event(
        self, event_type: str, job: Mapping[str, Any]
    ) -> ReconcileOutcome | None:
        if event_type == "DELETED":
            return None
        metadata = job.get("metadata", {})
        task_id = metadata.get("labels", {}).get("tidal.io/task-id")
        if not task_id:
            return None
        task = await self._task_repo.get(str(task_id))
        if task is None:
            return None
        async with self._lock(task.id):
            # P2-2: duplicate/replayed terminal observations are idempotent.
            if task.is_terminal:
                return ReconcileOutcome(task=task)
            if not (is_complete(job) or is_failed(job)):
                return await self._mark_running(task)
            return await self._handle_terminal(task, job)

    async def _mark_running(self, task: Task) -> ReconcileOutcome | None:
        if task.state is not TaskState.ADMITTED:
            return None
        updated, event = task.transition(
            RUNNING, self._now(task), "job_running", actor="system:runner"
        )
        await self._task_repo.save(updated)
        await self._events.publish(event)
        await self._run_workflow(updated)
        return ReconcileOutcome(task=updated, events=(event,))

    async def _run_workflow(self, task: Task) -> None:
        """P1-5: ADMITTED/RUNNING task -> WorkflowDef routing seam.

        In the production topology the sandboxed Job owns DAG execution; the
        runner still resolves the definition here (observability + fail-closed
        routing) and logs which workflow it delegated.  An injected in-process
        runner (embedded/single-process host or the production e2e) executes
        the workflow directly instead.
        """

        if self._workflow_runner is None:
            if self._workflow_catalog is not None:
                try:
                    workflow = self._workflow_catalog.find(task)
                except Exception:  # noqa: BLE001 - launch already fail-closed
                    logger.exception(
                        "workflow routing failed", extra={"task_id": task.id}
                    )
                    return
                if workflow is not None:
                    logger.info(
                        "workflow_delegated_to_sandbox",
                        extra={
                            "task_id": task.id,
                            "workflow_id": getattr(workflow, "id", ""),
                        },
                    )
            return
        try:
            await self._workflow_runner.on_admitted(task)
        except Exception:  # noqa: BLE001 - workflow failure is reported by its state
            logger.exception(
                "workflow execution failed", extra={"task_id": task.id}
            )

    async def _handle_terminal(
        self, task: Task, job: Mapping[str, Any]
    ) -> ReconcileOutcome:
        now = self._now(task)
        resync_events: list[TaskEvent] = []
        current = task
        if task.state is TaskState.ADMITTED:
            # A terminal Job observed while the task is still ADMITTED means the
            # RUNNING write-back was missed.  ADMITTED -> SUCCEEDED/FAILED is an
            # illegal edge, so resync through RUNNING first instead of failing
            # forever (the informer would otherwise retry in silence).
            current, resync_event = task.transition(
                RUNNING, now, "resync", actor="system:runner"
            )
            resync_events.append(resync_event)
        metadata = job.get("metadata", {})
        namespace = str(metadata.get("namespace", ""))
        job_name = str(metadata.get("name", ""))
        pods = await self._gateway.list_pods_by_job(namespace, job_name)
        exit_code, reason = extract_exit_code(pods)
        meta = await self._meta.get(task.id) or RunMetadata(
            task_id=task.id,
            tenant_id=task.tenant_id,
            job_name=job_name,
            updated_at=now,
        )
        plan = decide_terminal(
            exit_code=exit_code,
            reason=reason,
            disrupted=is_disrupted(job, pods),
            # P1-1: a persisted checkpoint step (URI reconstructed from the
            # heartbeat) is enough to requeue exit 75 instead of failing.
            has_checkpoint=self._has_checkpoint(meta, task),
            # P2-8: use the post-resync attempts (ADMITTED -> RUNNING bumps it).
            attempts=current.attempts,
            max_attempts=current.max_attempts,
            preemptions=meta.preemptions,
            max_preemptions=self._max_preemptions,
            retry_policy=self._retry,
            rng=self._rng_factory(),
            deadline_exceeded=failed_reason(job) == "DeadlineExceeded",
        )
        collection: ArtifactCollection | None = None
        if plan.collect_artifacts:
            collection = await self._collector.collect(current)
            if not collection.valid:
                metrics.ARTIFACT_INVALID.inc()
                plan = replace(
                    plan,
                    chain=(FAILED,),
                    error=collection.error,
                    collect_artifacts=False,
                )
        updated, plan_events = self._apply_plan(current, meta, plan, collection, now)
        events = [*resync_events, *plan_events]
        await self._task_repo.save(updated)
        # Persist retry/preemption bookkeeping before publishing so downstream
        # queue repair can honour the retry backoff recorded in RunMetadata.
        await self._update_meta(meta, plan, task, now)
        for event in events:
            await self._events.publish(event)
        if plan.delete_job and job_name:
            await self._gateway.delete_job(namespace, job_name, "Background")
        await self._run_attempt_hook(updated, plan)
        await self._run_terminal_hook(updated)
        metrics.JOB_TERMINAL.labels(
            exit_code=str(exit_code if exit_code is not None else ORPHAN_EXIT)
        ).inc()
        return ReconcileOutcome(
            task=updated, events=tuple(events), plan=plan, job_name=job_name
        )

    @staticmethod
    def _has_checkpoint(meta: RunMetadata, task: Task) -> bool:
        return bool(
            meta.checkpoint_uri
            or task.checkpoint_uri
            or meta.checkpoint_step > 0
            or task.checkpoint_step > 0
        )

    def _apply_plan(
        self,
        task: Task,
        meta: RunMetadata,
        plan: TerminalPlan,
        collection: ArtifactCollection | None,
        now: datetime,
    ) -> tuple[Task, list[TaskEvent]]:
        current = task
        if meta.checkpoint_uri and current.checkpoint_uri != meta.checkpoint_uri:
            current = current.with_checkpoint(
                meta.checkpoint_uri, meta.checkpoint_step, now
            )
        elif meta.checkpoint_step > current.checkpoint_step:
            current = current.model_copy(
                update={"checkpoint_step": meta.checkpoint_step}
            )
        events: list[TaskEvent] = []
        # P2-2: skip chain entries the task has already reached (duplicate or
        # late event), so CHECKPOINTED->CHECKPOINTED is never attempted.
        chain = plan.chain
        if current.state in chain:
            chain = chain[chain.index(current.state) + 1 :]
        for target in chain:
            current, event = current.transition(
                target, now, self._event_reason(target, plan), actor="system:runner"
            )
            events.append(event)
        updates: dict[str, Any] = {}
        if plan.error is not None:
            updates["error"] = plan.error
        elif plan.chain[-1] is SUCCEEDED and collection and collection.result_uri:
            updates["result_uri"] = collection.result_uri
            updates["error"] = None
        if updates:
            updates["updated_at"] = current.updated_at
            current = current.model_copy(update=updates)
        return current, events

    async def _run_attempt_hook(self, task: Task, plan: TerminalPlan) -> None:
        """P1-6: release attempt-scoped resources (namespace lease).

        Called whenever the attempt ends: terminal state *or* ``delete_job``
        on retry/preemption.
        """

        if self._attempt_hook is None:
            return
        if not (task.is_terminal or plan.delete_job):
            return
        try:
            await self._attempt_hook(task)
        except Exception:  # noqa: BLE001 - cleanup failure never rewinds state
            logger.exception("attempt hook failed", extra={"task_id": task.id})

    async def _run_terminal_hook(self, task: Task) -> None:
        """Fan out SUCCEEDED/FAILED to distribution and notification hooks."""

        if self._terminal_hook is None or task.state not in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
        }:
            return
        try:
            await self._terminal_hook(task)
        except Exception:  # noqa: BLE001 - downstream failure never rewinds state
            logger.exception(
                "terminal hook failed", extra={"task_id": task.id}
            )

    @staticmethod
    def _event_reason(target: TaskState, plan: TerminalPlan) -> str:
        if target is CHECKPOINTED:
            return "checkpoint_saved"
        if target is PREEMPTED:
            return "preempted"
        if target is QUEUED:
            return plan.error or "requeued"
        if target is SUCCEEDED:
            return "job_complete"
        return plan.error or "job_failed"

    async def _update_meta(
        self, meta: RunMetadata, plan: TerminalPlan, task: Task, now: datetime
    ) -> None:
        updated = meta
        if plan.counts_preemption:
            updated = updated.with_preemption(
                meta.checkpoint_uri or task.checkpoint_uri,
                meta.checkpoint_step or task.checkpoint_step,
                now,
            )
            metrics.PREEMPTION_TOTAL.inc()
        elif plan.retry_after_s is not None:
            updated = updated.with_retry_after(
                now + timedelta(seconds=plan.retry_after_s), now
            )
            metrics.RETRY_TOTAL.inc()
        if plan.delete_job:
            updated = updated.with_job(None, None, now)
        if updated is not meta:
            await self._meta.save(updated)