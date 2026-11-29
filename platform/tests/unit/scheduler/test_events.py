"""S-07: runner/watchdog event ingestion, dedupe and retry orchestration."""

from __future__ import annotations

import json
from datetime import timedelta

import fakeredis.aioredis
import pytest

from services.scheduler.adapters.memory import (
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.events import (
    EventBatch,
    EventConsumer,
    MemoryEventDeduper,
    MemoryEventStream,
    RedisStreamClient,
    StreamEvent,
    parse_stream_event,
    retry_delay_s,
)
from services.scheduler.preemption import PreemptionReport
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryEventSink, MemoryTenantRepo
from tidal.models import TaskState

NEXT_WINDOW = FIXED_NOW + timedelta(hours=23)


def state_event(
    task_id: str,
    to_state: str,
    *,
    event_id: str = "e1",
    exit_code: int | None = None,
    attempts: int = 1,
) -> StreamEvent:
    payload = {
        "task_id": task_id,
        "to_state": to_state,
        "reason": "runner",
        "attempts": attempts,
    }
    if exit_code is not None:
        payload["exit_code"] = exit_code
    return StreamEvent(event_id=event_id, kind="state", payload=payload)


async def setup(task=None, enqueue: bool = True):
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tenants.save(make_tenant())
    if task is not None:
        await tasks.save(task)
        if enqueue:
            await queue.enqueue(
                make_entry(
                    task_id=task.id,
                    tenant_id=task.tenant_id,
                    priority=task.priority,
                    deadline=task.deadline,
                    queued_at=task.queued_at or FIXED_NOW,
                )
            )
    return tasks, queue, tenants


def consumer(tasks, queue, sink, **kwargs):
    return EventConsumer(
        tasks,
        queue,
        sink,
        max_attempts=kwargs.pop("max_attempts", 3),
        retry_base_s=kwargs.pop("retry_base_s", 30.0),
        retry_cap_s=kwargs.pop("retry_cap_s", 900.0),
        next_window_start=kwargs.pop("next_window_start", lambda now: NEXT_WINDOW),
        preemption=kwargs.pop("preemption", None),
        deduper=kwargs.pop("deduper", MemoryEventDeduper()),
        max_delivery_attempts=kwargs.pop("max_delivery_attempts", 3),
    )


def test_parse_stream_event__data_json_and_nonce() -> None:
    raw = {
        "data": json.dumps(
            {
                "type": "emergency_preemption",
                "nonce": "n-1",
                "need_slots": 4,
                "ts": FIXED_NOW.isoformat(),
            }
        )
    }
    event = parse_stream_event(raw)
    assert event is not None
    assert event.kind == "emergency_preemption"
    assert event.event_id == "n-1"
    assert event.payload["need_slots"] == 4
    assert event.ts == FIXED_NOW


def test_parse_stream_event__missing_identity_or_kind__none() -> None:
    assert parse_stream_event({"type": "state", "task_id": "x"}) is None
    assert parse_stream_event({"event_id": "e1", "data": "{}"}) is None
    assert parse_stream_event({"event_id": "e1", "type": "state", "ts": "not-a-date"}) is None


def test_parse_stream_event__bad_json__none() -> None:
    assert parse_stream_event({"data": "{oops"}) is None


def test_retry_delay__exponential_and_capped() -> None:
    assert retry_delay_s(1) == 30.0
    assert retry_delay_s(2) == 60.0
    assert retry_delay_s(3) == 120.0
    assert retry_delay_s(20) == 900.0
    assert retry_delay_s(0) == 30.0


def test_memory_deduper__bounded_and_idempotent() -> None:
    deduper = MemoryEventDeduper(max_entries=2)
    assert deduper.seen("a") is False
    deduper.mark("a")
    assert deduper.seen("a") is True
    deduper.mark("b")
    deduper.mark("c")
    assert deduper.seen("a") is False  # evicted
    assert deduper.seen("b") is True


async def test_running_event__attempts_increment_and_event_published() -> None:
    task = make_task(state=TaskState.ADMITTED, attempts=0)
    tasks, queue, _ = await setup(task, enqueue=False)
    sink = MemoryEventSink()
    outcome = await consumer(tasks, queue, sink).handle(
        state_event(task.id, "RUNNING"), FIXED_NOW
    )
    assert outcome.status == "applied"
    stored = await tasks.get(task.id)
    assert stored.state is TaskState.RUNNING
    assert stored.attempts == 1
    assert sink.events[-1].to_state is TaskState.RUNNING


async def test_duplicate_event__processed_once() -> None:
    task = make_task(state=TaskState.ADMITTED, attempts=0)
    tasks, queue, _ = await setup(task, enqueue=False)
    sink = MemoryEventSink()
    cons = consumer(tasks, queue, sink)
    event = state_event(task.id, "RUNNING", event_id="dup")
    assert (await cons.handle(event, FIXED_NOW)).status == "applied"
    second = await cons.handle(event, FIXED_NOW)
    assert second.status == "duplicate"
    assert (await tasks.get(task.id)).attempts == 1
    assert len(sink.events) == 1


async def test_invalid_to_state__invalid() -> None:
    task = make_task(state=TaskState.RUNNING)
    tasks, queue, _ = await setup(task, enqueue=False)
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "NOT_A_STATE"), FIXED_NOW
    )
    assert outcome.status == "invalid"


async def test_missing_task__missing() -> None:
    tasks, queue, _ = await setup()
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event("f" * 32, "RUNNING"), FIXED_NOW
    )
    assert outcome.status == "missing"


async def test_illegal_transition__conflict_and_state_unchanged() -> None:
    task = make_task(state=TaskState.QUEUED)
    tasks, queue, _ = await setup(task)
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "RUNNING"), FIXED_NOW
    )
    assert outcome.status == "conflict"
    assert (await tasks.get(task.id)).state is TaskState.QUEUED


async def test_checkpoint_exit75__requeued_without_attempt_cost() -> None:
    task = make_task(state=TaskState.RUNNING, attempts=1, started_at=FIXED_NOW)
    tasks, queue, _ = await setup(task)
    sink = MemoryEventSink()
    outcome = await consumer(tasks, queue, sink).handle(
        state_event(task.id, "FAILED", exit_code=75), FIXED_NOW
    )
    assert outcome.status == "applied"
    stored = await tasks.get(task.id)
    assert stored.state is TaskState.QUEUED
    assert stored.attempts == 1
    entry = await queue.get(task.id)
    assert entry.run_after == NEXT_WINDOW
    transitions = [(e.from_state, e.to_state) for e in sink.events]
    assert (TaskState.RUNNING, TaskState.CHECKPOINTED) in transitions
    assert (TaskState.CHECKPOINTED, TaskState.PREEMPTED) in transitions


async def test_checkpointed_event__requeued_for_next_window() -> None:
    task = make_task(state=TaskState.RUNNING, attempts=2)
    tasks, queue, _ = await setup(task)
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "CHECKPOINTED"), FIXED_NOW
    )
    assert outcome.status == "applied"
    assert (await tasks.get(task.id)).state is TaskState.QUEUED
    assert (await queue.get(task.id)).run_after == NEXT_WINDOW


async def test_retryable_failure__requeued_with_backoff() -> None:
    task = make_task(state=TaskState.RUNNING, attempts=1)
    tasks, queue, _ = await setup(task)
    sink = MemoryEventSink()
    outcome = await consumer(tasks, queue, sink).handle(
        state_event(task.id, "FAILED", exit_code=2), FIXED_NOW
    )
    assert outcome.status == "applied"
    stored = await tasks.get(task.id)
    assert stored.state is TaskState.QUEUED
    assert stored.attempts == 1
    assert (await queue.get(task.id)).run_after == FIXED_NOW + timedelta(seconds=30)
    transitions = [(e.from_state, e.to_state) for e in sink.events]
    assert (TaskState.RUNNING, TaskState.FAILED) in transitions
    assert (TaskState.FAILED, TaskState.QUEUED) in transitions


async def test_retryable_failure__attempts_exhausted__terminal() -> None:
    task = make_task(state=TaskState.RUNNING, attempts=3, max_attempts=3)
    tasks, queue, _ = await setup(task)
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "FAILED", exit_code=2), FIXED_NOW
    )
    assert outcome.status == "applied"
    stored = await tasks.get(task.id)
    assert stored.state is TaskState.FAILED
    assert (await queue.depth())["__global__"] == 0


async def test_fatal_failure__terminal() -> None:
    task = make_task(state=TaskState.RUNNING, attempts=1)
    tasks, queue, _ = await setup(task)
    await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "FAILED", exit_code=1), FIXED_NOW
    )
    assert (await tasks.get(task.id)).state is TaskState.FAILED


async def test_success_and_cancel__queue_completed() -> None:
    success = make_task(id="a" * 32, state=TaskState.RUNNING)
    cancelled = make_task(id="b" * 32, state=TaskState.RUNNING)
    tasks, queue, _ = await setup(success)
    await queue.enqueue(make_entry(task_id=cancelled.id, enqueue_seq=1001))
    await tasks.save(cancelled)
    cons = consumer(tasks, queue, MemoryEventSink())
    await cons.handle(state_event(success.id, "SUCCEEDED", event_id="s"), FIXED_NOW)
    await cons.handle(state_event(cancelled.id, "CANCELLED", event_id="c"), FIXED_NOW)
    assert (await tasks.get(success.id)).state is TaskState.SUCCEEDED
    assert (await tasks.get(cancelled.id)).state is TaskState.CANCELLED
    assert (await queue.depth())["__global__"] == 0


async def test_usage_event__accumulates() -> None:
    task = make_task(state=TaskState.RUNNING, tokens_used=10, cpu_seconds=1.0)
    tasks, queue, _ = await setup(task)
    event = StreamEvent(
        event_id="u1",
        kind="usage",
        payload={"task_id": task.id, "tokens": 5, "cpu_seconds": 2.5},
    )
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(event, FIXED_NOW)
    assert outcome.status == "applied"
    stored = await tasks.get(task.id)
    assert stored.tokens_used == 15
    assert stored.cpu_seconds == 3.5


class FakePreemption:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def execute_emergency(self, need_slots, now, *, exclude=frozenset()):
        self.calls.append(need_slots)
        return PreemptionReport(signaled=("a" * 32,))


async def test_emergency_event__triggers_preemption_once() -> None:
    tasks, queue, _ = await setup()
    preemption = FakePreemption()
    cons = consumer(tasks, queue, MemoryEventSink(), preemption=preemption)
    event = StreamEvent(
        event_id="n-1", kind="emergency_preemption", payload={"need_slots": 4}
    )
    outcome = await cons.handle(event, FIXED_NOW)
    assert outcome.status == "applied"
    assert outcome.victims == ("a" * 32,)
    assert preemption.calls == [4.0]
    duplicate = await cons.handle(event, FIXED_NOW)
    assert duplicate.status == "duplicate"
    assert preemption.calls == [4.0]


async def test_unknown_kind__invalid() -> None:
    tasks, queue, _ = await setup()
    event = StreamEvent(event_id="x", kind="mystery", payload={})
    assert (await consumer(tasks, queue, MemoryEventSink()).handle(event, FIXED_NOW)).status == "invalid"


async def test_poll__acks_every_event_and_counts() -> None:
    task = make_task(state=TaskState.ADMITTED, attempts=0)
    tasks, queue, _ = await setup(task, enqueue=False)
    stream = MemoryEventStream(
        [
            state_event(task.id, "RUNNING", event_id="a"),
            StreamEvent(event_id="bad", kind="mystery", payload={}),
        ]
    )
    batch = await consumer(tasks, queue, MemoryEventSink()).poll(stream, FIXED_NOW)
    assert isinstance(batch, EventBatch)
    assert batch.processed == 2
    assert batch.applied == 1
    assert batch.invalid == 1
    assert stream.acked == ["a", "bad"]


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def test_redis_stream__publish_read_ack(redis) -> None:
    stream = RedisStreamClient(redis, block_ms=10)
    await stream.ensure_group()
    await stream.publish({"type": "state", "event_id": "e1", "task_id": "t"})
    events = await stream.read(10)
    assert len(events) == 1
    assert events[0].event_id == "e1"
    await stream.ack(events[0].event_id)
    assert await stream.read(10) == []
    await stream.ensure_group()  # idempotent

class FailingTaskStore(MemorySchedulerTaskStore):
    async def get(self, task_id):
        raise RuntimeError("pg down")


async def test_handler_exception__error_status_and_deduped() -> None:
    store = FailingTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    outcome = await consumer(store, queue, MemoryEventSink()).handle(
        state_event("a" * 32, "RUNNING", event_id="boom"), FIXED_NOW
    )
    assert outcome.status == "error"


async def test_preempted_event__requeues() -> None:
    task = make_task(state=TaskState.RUNNING)
    tasks, queue, _ = await setup(task)
    sink = MemoryEventSink()
    outcome = await consumer(tasks, queue, sink).handle(
        state_event(task.id, "PREEMPTED"), FIXED_NOW
    )
    assert outcome.status == "applied"
    assert (await tasks.get(task.id)).state is TaskState.QUEUED
    assert (await queue.get(task.id)).run_after == NEXT_WINDOW


async def test_checkpoint_event_on_wrong_state__conflict() -> None:
    task = make_task(state=TaskState.QUEUED)
    tasks, queue, _ = await setup(task)
    outcome = await consumer(tasks, queue, MemoryEventSink()).handle(
        state_event(task.id, "CHECKPOINTED"), FIXED_NOW
    )
    assert outcome.status == "conflict"


async def test_usage_event__invalid_and_missing() -> None:
    tasks, queue, _ = await setup()
    cons = consumer(tasks, queue, MemoryEventSink())
    invalid = StreamEvent(
        event_id="u1", kind="usage", payload={"task_id": "x", "tokens": "lots"}
    )
    negative = StreamEvent(
        event_id="u2", kind="usage", payload={"task_id": "x", "tokens": -1}
    )
    missing = StreamEvent(
        event_id="u3", kind="usage", payload={"task_id": "f" * 32, "tokens": 1}
    )
    assert (await cons.handle(invalid, FIXED_NOW)).status == "invalid"
    assert (await cons.handle(negative, FIXED_NOW)).status == "invalid"
    assert (await cons.handle(missing, FIXED_NOW)).status == "missing"


async def test_emergency_event__invalid_slots_and_no_executor() -> None:
    tasks, queue, _ = await setup()
    invalid = StreamEvent(
        event_id="n-bad", kind="emergency_preemption", payload={"need_slots": "NaN-ish"}
    )
    with_executor = consumer(
        tasks, queue, MemoryEventSink(), preemption=FakePreemption()
    )
    assert (await with_executor.handle(invalid, FIXED_NOW)).status == "invalid"
    ignored = StreamEvent(event_id="n-2", kind="emergency_preemption", payload={})
    assert (await consumer(tasks, queue, MemoryEventSink()).handle(ignored, FIXED_NOW)).status == "ignored"


async def test_mining_event__ignored() -> None:
    tasks, queue, _ = await setup()
    event = StreamEvent(event_id="m-1", kind="mining_suspect", payload={})
    assert (await consumer(tasks, queue, MemoryEventSink()).handle(event, FIXED_NOW)).status == "ignored"


class FailingSink:
    async def publish(self, event):
        raise RuntimeError("stream down")


async def test_publish_failure__transition_still_applied() -> None:
    task = make_task(state=TaskState.ADMITTED)
    tasks, queue, _ = await setup(task, enqueue=False)
    outcome = await consumer(tasks, queue, FailingSink()).handle(
        state_event(task.id, "RUNNING"), FIXED_NOW
    )
    assert outcome.status == "applied"
    assert (await tasks.get(task.id)).state is TaskState.RUNNING


async def test_poll__empty_stream() -> None:
    tasks, queue, _ = await setup()
    batch = await consumer(tasks, queue, MemoryEventSink()).poll(
        MemoryEventStream([]), FIXED_NOW
    )
    assert batch.processed == 0


class FlakyTaskStore(MemorySchedulerTaskStore):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.remaining = failures

    async def get(self, task_id):
        if self.remaining > 0:
            self.remaining -= 1
            raise RuntimeError("pg down")
        return await super().get(task_id)


async def test_error_event_is_not_deduped() -> None:
    store = FailingTaskStore()
    cons = consumer(store, MemorySchedulerQueue(clock=lambda: FIXED_NOW), MemoryEventSink())
    event = state_event("a" * 32, "RUNNING", event_id="boom")
    assert (await cons.handle(event, FIXED_NOW)).status == "error"
    assert (await cons.handle(event, FIXED_NOW)).status == "error"


async def test_poll__failure_not_acked_until_retry_succeeds() -> None:
    task = make_task(state=TaskState.ADMITTED, attempts=0)
    store = FlakyTaskStore(failures=1)
    await store.save(task)
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    stream = MemoryEventStream([state_event(task.id, "RUNNING", event_id="r1")])
    cons = consumer(store, queue, MemoryEventSink())
    first = await cons.poll(stream, FIXED_NOW)
    assert first.processed == 1
    assert stream.acked == []
    assert cons._pending  # type: ignore[attr-defined]
    second = await cons.poll(stream, FIXED_NOW)
    assert second.retried == 1
    assert stream.acked == ["r1"]
    assert (await store.get(task.id)).state is TaskState.RUNNING


async def test_poll__poison_event_dead_lettered_after_budget() -> None:
    store = FlakyTaskStore(failures=100)
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    stream = MemoryEventStream([state_event("a" * 32, "RUNNING", event_id="poison")])
    cons = consumer(store, queue, MemoryEventSink(), max_delivery_attempts=3)
    first = await cons.poll(stream, FIXED_NOW)
    second = await cons.poll(stream, FIXED_NOW)
    third = await cons.poll(stream, FIXED_NOW)
    assert first.dead_lettered == 0 and second.dead_lettered == 0
    assert third.dead_lettered == 1
    assert stream.acked == ["poison"]
    assert [event.event_id for event in cons.dead_letters] == ["poison"]
    fourth = await cons.poll(stream, FIXED_NOW)
    assert fourth.processed == 0 and fourth.dead_lettered == 0


class FlakyPreemption(FakePreemption):
    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def execute_emergency(self, need_slots, now, *, exclude=frozenset()):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("preemption backend down")
        return await super().execute_emergency(need_slots, now, exclude=exclude)


async def test_emergency_event_failure_is_retried_not_lost() -> None:
    tasks, queue, _ = await setup()
    preemption = FlakyPreemption()
    stream = MemoryEventStream(
        [StreamEvent(event_id="n-1", kind="emergency_preemption", payload={"need_slots": 4})]
    )
    cons = consumer(tasks, queue, MemoryEventSink(), preemption=preemption)
    first = await cons.poll(stream, FIXED_NOW)
    assert first.processed == 1
    assert stream.acked == []
    second = await cons.poll(stream, FIXED_NOW)
    assert second.retried == 1
    assert stream.acked == ["n-1"]
    assert preemption.calls == [4.0]
