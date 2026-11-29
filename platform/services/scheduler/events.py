"""Runner/watchdog event consumer with retry and dedupe (S-07).

At-least-once stream delivery plus idempotent transitions: every event is
acked after handling, every mutation is a CAS transition, and duplicate
``event_id`` values are dropped.  Exit code 75 (checkpointed preemption) never
consumes an attempt; retryable failures (2/76) re-queue with exponential
backoff up to ``max_attempts``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from services.scheduler.ports import DispatchQueueStore, SchedulerTaskStore
from services.scheduler.preemption import PreemptionExecutor
from services.scheduler.stream import (
    EventDeduper,
    EventStream,
    MemoryEventDeduper,
    MemoryEventStream,
    RedisStreamClient,
    StreamEvent,
    parse_stream_event,
)
from tidal.errors import InvalidTransition
from tidal.models import Task, TaskEvent
from tidal.ports import EventSink
from tidal.statemachine import TaskState

__all__ = [
    "EventBatch",
    "EventConsumer",
    "EventOutcome",
    "MemoryEventDeduper",
    "MemoryEventStream",
    "RedisStreamClient",
    "StreamEvent",
    "parse_stream_event",
    "retry_delay_s",
]

logger = logging.getLogger(__name__)

DEFAULT_RETRY_BASE_S = 30.0
DEFAULT_RETRY_CAP_S = 900.0
DEFAULT_MAX_DELIVERY_ATTEMPTS = 3
EXIT_OK = 0
EXIT_FATAL = 1
EXIT_RETRYABLE = 2
EXIT_PREEMPTED = 75
EXIT_TIMEOUT = 76
RETRYABLE_EXIT_CODES = frozenset({EXIT_RETRYABLE, EXIT_TIMEOUT})

STATUS_APPLIED = "applied"
STATUS_DUPLICATE = "duplicate"
STATUS_INVALID = "invalid"
STATUS_MISSING = "missing"
STATUS_CONFLICT = "conflict"
STATUS_IGNORED = "ignored"
STATUS_ERROR = "error"


@dataclass(frozen=True)
class EventOutcome:
    status: str
    task_id: str | None = None
    transitions: tuple[tuple[TaskState, TaskState], ...] = ()
    victims: tuple[str, ...] = ()


@dataclass(frozen=True)
class EventBatch:
    processed: int = 0
    applied: int = 0
    duplicates: int = 0
    invalid: int = 0
    missing: int = 0
    conflicts: int = 0
    victims: tuple[str, ...] = ()
    retried: int = 0
    dead_lettered: int = 0


def retry_delay_s(
    attempts: int, *, base_s: float = DEFAULT_RETRY_BASE_S, cap_s: float = DEFAULT_RETRY_CAP_S
) -> float:
    exponent = min(max(0, attempts - 1), 16)
    return min(cap_s, base_s * float(2**exponent))


class EventConsumer:
    def __init__(
        self,
        tasks: SchedulerTaskStore,
        queue: DispatchQueueStore,
        event_sink: EventSink,
        *,
        max_attempts: int = 3,
        retry_base_s: float = DEFAULT_RETRY_BASE_S,
        retry_cap_s: float = DEFAULT_RETRY_CAP_S,
        next_window_start: Callable[[datetime], datetime | None] | None = None,
        preemption: PreemptionExecutor | None = None,
        deduper: EventDeduper | None = None,
        metrics: object | None = None,
        max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
    ) -> None:
        self._tasks = tasks
        self._queue = queue
        self._events = event_sink
        self._max_attempts = max_attempts
        self._retry_base_s = retry_base_s
        self._retry_cap_s = retry_cap_s
        self._next_window_start = next_window_start or (lambda now: None)
        self._preemption = preemption
        self._deduper = deduper or MemoryEventDeduper()
        self._metrics = metrics
        self._max_delivery_attempts = max(1, max_delivery_attempts)
        self._pending: dict[str, StreamEvent] = {}
        self._delivery_attempts: dict[str, int] = {}
        self.dead_letters: list[StreamEvent] = []

    async def handle(self, event: StreamEvent, now: datetime) -> EventOutcome:
        if self._deduper.seen(event.event_id):
            return EventOutcome(STATUS_DUPLICATE)
        try:
            outcome = await self._dispatch(event, now)
        except InvalidTransition:
            outcome = EventOutcome(STATUS_CONFLICT)
        except Exception:
            # A transient failure must not be marked/acked: dropping an
            # emergency-preemption event here would silently fail open.
            logger.exception("event handling failed", extra={"event_id": event.event_id})
            self._notify("event_failure")
            return EventOutcome(STATUS_ERROR)
        self._deduper.mark(event.event_id)
        return outcome

    async def _dispatch(self, event: StreamEvent, now: datetime) -> EventOutcome:
        # P2-9: runner state transitions are authoritative in PG task_events;
        # the runner feeds *usage* deltas onto this stream (the only live
        # writer of tokens/cpu).  ``state`` remains supported for external
        # producers (tests/operators) but is not the production state channel.
        if event.kind == "state":
            return await self._handle_state(event, now)
        if event.kind == "usage":
            return await self._handle_usage(event, now)
        if event.kind == "emergency_preemption":
            return await self._handle_emergency(event, now)
        if event.kind == "mining_suspect":
            self._notify("mining_alert")
            return EventOutcome(STATUS_IGNORED)
        return EventOutcome(STATUS_INVALID)

    async def _handle_state(self, event: StreamEvent, now: datetime) -> EventOutcome:
        payload = event.payload
        task_id = payload.get("task_id")
        target = payload.get("to_state")
        if not isinstance(task_id, str) or not isinstance(target, str):
            return EventOutcome(STATUS_INVALID)
        try:
            to_state = TaskState(target)
        except ValueError:
            return EventOutcome(STATUS_INVALID)
        task = await self._tasks.get(task_id)
        if task is None:
            return EventOutcome(STATUS_MISSING, task_id=task_id)
        reason = str(payload.get("reason", "runner"))
        actor = str(payload.get("actor", "system:runner"))
        exit_code = payload.get("exit_code")
        if to_state is TaskState.RUNNING:
            return await self._transition(task, TaskState.RUNNING, now, reason, actor)
        if to_state is TaskState.CHECKPOINTED:
            return await self._checkpoint(task, now, reason, actor)
        if to_state is TaskState.PREEMPTED:
            return await self._preempted(task, now, reason, actor)
        if to_state in (TaskState.SUCCEEDED, TaskState.CANCELLED):
            return await self._terminal(task, to_state, now, reason, actor)
        if to_state is TaskState.FAILED:
            return await self._failed(task, exit_code, now, reason, actor)
        return EventOutcome(STATUS_INVALID)

    async def _transition(
        self,
        task: Task,
        to_state: TaskState,
        now: datetime,
        reason: str,
        actor: str,
        expected: TaskState | None = None,
    ) -> EventOutcome:
        source = expected or task.state
        result = await self._tasks.cas_transition(
            task.id, source, to_state, now, reason=reason, actor=actor
        )
        if result is None:
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        await self._publish(result[1])
        return EventOutcome(
            STATUS_APPLIED, task_id=task.id, transitions=((source, to_state),)
        )

    async def _checkpoint(
        self, task: Task, now: datetime, reason: str, actor: str
    ) -> EventOutcome:
        if task.state is not TaskState.RUNNING:
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        checkpoint = await self._tasks.cas_transition(
            task.id, TaskState.RUNNING, TaskState.CHECKPOINTED, now, reason=reason, actor=actor
        )
        if checkpoint is None:
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        await self._publish(checkpoint[1])
        preempted = await self._tasks.cas_transition(
            task.id,
            TaskState.CHECKPOINTED,
            TaskState.PREEMPTED,
            now,
            reason=reason,
            actor=actor,
        )
        if preempted is None:
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        await self._publish(preempted[1])
        requeued = await self._preempt_and_requeue(task.id, now, reason, actor)
        if requeued.status != STATUS_APPLIED:
            return requeued
        return EventOutcome(
            STATUS_APPLIED,
            task_id=task.id,
            transitions=(
                (TaskState.RUNNING, TaskState.CHECKPOINTED),
                (TaskState.CHECKPOINTED, TaskState.PREEMPTED),
                *requeued.transitions,
            ),
        )

    async def _preempted(
        self, task: Task, now: datetime, reason: str, actor: str
    ) -> EventOutcome:
        if task.state not in (TaskState.RUNNING, TaskState.CHECKPOINTED):
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        preempted = await self._tasks.cas_transition(
            task.id, task.state, TaskState.PREEMPTED, now, reason=reason, actor=actor
        )
        if preempted is None:
            return EventOutcome(STATUS_CONFLICT, task_id=task.id)
        await self._publish(preempted[1])
        return await self._preempt_and_requeue(task.id, now, reason, actor)

    async def _preempt_and_requeue(
        self, task_id: str, now: datetime, reason: str, actor: str
    ) -> EventOutcome:
        del reason
        requeue = await self._tasks.cas_transition(
            task_id,
            TaskState.PREEMPTED,
            TaskState.QUEUED,
            now,
            reason="preempt_resume",
            actor=actor,
        )
        if requeue is None:
            return EventOutcome(STATUS_CONFLICT, task_id=task_id)
        await self._publish(requeue[1])
        await self._queue.requeue_task(
            task_id, run_after=self._next_window_start(now)
        )
        return EventOutcome(
            STATUS_APPLIED,
            task_id=task_id,
            transitions=((TaskState.PREEMPTED, TaskState.QUEUED),),
        )

    async def _terminal(
        self,
        task: Task,
        to_state: TaskState,
        now: datetime,
        reason: str,
        actor: str,
    ) -> EventOutcome:
        outcome = await self._transition(task, to_state, now, reason, actor)
        if outcome.status == STATUS_APPLIED:
            await self._queue.complete(task.id)
        return outcome

    async def _failed(
        self,
        task: Task,
        exit_code: object,
        now: datetime,
        reason: str,
        actor: str,
    ) -> EventOutcome:
        if exit_code == EXIT_PREEMPTED:
            return await self._checkpoint(task, now, reason, actor)
        retryable = isinstance(exit_code, int) and exit_code in RETRYABLE_EXIT_CODES
        if retryable and task.attempts < self._max_attempts:
            failed = await self._transition(
                task, TaskState.FAILED, now, reason, actor
            )
            if failed.status != STATUS_APPLIED:
                return failed
            retry_now = now
            requeued = await self._transition(
                task.model_copy(update={"state": TaskState.FAILED}),
                TaskState.QUEUED,
                retry_now,
                "retry",
                actor,
            )
            if requeued.status != STATUS_APPLIED:
                return requeued
            delay = retry_delay_s(
                task.attempts, base_s=self._retry_base_s, cap_s=self._retry_cap_s
            )
            await self._queue.requeue_task(
                task.id, run_after=now + timedelta(seconds=delay)
            )
            return EventOutcome(
                STATUS_APPLIED,
                task_id=task.id,
                transitions=(
                    (TaskState.RUNNING, TaskState.FAILED),
                    (TaskState.FAILED, TaskState.QUEUED),
                ),
            )
        return await self._terminal(task, TaskState.FAILED, now, reason, actor)

    async def _handle_usage(self, event: StreamEvent, now: datetime) -> EventOutcome:
        payload = event.payload
        task_id = payload.get("task_id")
        if not isinstance(task_id, str):
            return EventOutcome(STATUS_INVALID)
        try:
            tokens = int(payload.get("tokens", 0))
            cpu_seconds = float(payload.get("cpu_seconds", 0.0))
        except (TypeError, ValueError):
            return EventOutcome(STATUS_INVALID)
        if tokens < 0 or cpu_seconds < 0:
            return EventOutcome(STATUS_INVALID)
        task = await self._tasks.get(task_id)
        if task is None:
            return EventOutcome(STATUS_MISSING, task_id=task_id)
        await self._tasks.save(task.with_usage(tokens, cpu_seconds, now))
        return EventOutcome(STATUS_APPLIED, task_id=task_id)

    async def _handle_emergency(
        self, event: StreamEvent, now: datetime
    ) -> EventOutcome:
        if self._preemption is None:
            return EventOutcome(STATUS_IGNORED)
        try:
            need_slots = max(1.0, float(event.payload.get("need_slots", 1.0)))
        except (TypeError, ValueError):
            return EventOutcome(STATUS_INVALID)
        report = await self._preemption.execute_emergency(need_slots, now)
        return EventOutcome(STATUS_APPLIED, victims=report.signaled)

    async def poll(
        self, stream: EventStream, now: datetime, *, count: int = 100
    ) -> EventBatch:
        counts = {
            STATUS_APPLIED: 0,
            STATUS_DUPLICATE: 0,
            STATUS_INVALID: 0,
            STATUS_MISSING: 0,
            STATUS_CONFLICT: 0,
        }
        victims: list[str] = []
        retried, dead_lettered = await self._retry_pending(stream, now)
        events = await stream.read(count)
        for event in events:
            outcome = await self.handle(event, now)
            if outcome.status == STATUS_ERROR:
                # Leave the event unacked; it is retried on the next poll and
                # dead-lettered (then acked) after the attempt budget.
                if await self._register_failure(event, stream, now):
                    dead_lettered += 1
                continue
            if outcome.status in counts:
                counts[outcome.status] += 1
            victims.extend(outcome.victims)
            await stream.ack(event.event_id)
        return EventBatch(
            processed=len(events),
            applied=counts[STATUS_APPLIED],
            duplicates=counts[STATUS_DUPLICATE],
            invalid=counts[STATUS_INVALID],
            missing=counts[STATUS_MISSING],
            conflicts=counts[STATUS_CONFLICT],
            victims=tuple(victims),
            retried=retried,
            dead_lettered=dead_lettered,
        )

    async def _retry_pending(
        self, stream: EventStream, now: datetime
    ) -> tuple[int, int]:
        retried = 0
        dead_lettered = 0
        for event_id, event in list(self._pending.items()):
            outcome = await self.handle(event, now)
            if outcome.status == STATUS_ERROR:
                if await self._register_failure(event, stream, now):
                    dead_lettered += 1
                continue
            self._pending.pop(event_id, None)
            self._delivery_attempts.pop(event_id, None)
            await stream.ack(event_id)
            retried += 1
        return retried, dead_lettered

    async def _register_failure(
        self, event: StreamEvent, stream: EventStream, now: datetime
    ) -> bool:
        del now
        attempts = self._delivery_attempts.get(event.event_id, 0) + 1
        self._delivery_attempts[event.event_id] = attempts
        self._notify("event_retry", attempts)
        if attempts < self._max_delivery_attempts:
            self._pending[event.event_id] = event
            return False
        # Poison event: record a dead letter and ack so it cannot block the
        # stream forever (an operator alert is emitted via the metric).
        self._pending.pop(event.event_id, None)
        self._delivery_attempts.pop(event.event_id, None)
        self.dead_letters.append(event)
        self._notify("event_dead_letter")
        logger.error(
            "event dead-lettered",
            extra={"event_id": event.event_id, "kind": event.kind, "attempts": attempts},
        )
        await stream.ack(event.event_id)
        return True

    async def _publish(self, event: TaskEvent) -> None:
        try:
            await self._events.publish(event)
        except Exception:
            logger.warning("event publish failed", exc_info=True)
            self._notify("event_publish_failure")

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder(*args)