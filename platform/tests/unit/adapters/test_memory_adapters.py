from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from tests.conftest import (
    FIXED_NOW,
    make_entry,
    make_task,
    make_tenant,
)
from tidal.adapters.memory import (
    AGGREGATE_TASK_ID,
    GLOBAL_DEPTH_KEY,
    MemoryAuditRepo,
    MemoryEventSink,
    MemoryQueueRepo,
    MemoryTaskRepo,
    MemoryTenantRepo,
    MemoryUsageRepo,
    RecordingJobLauncher,
    StaticMetricsSource,
)
from tidal.errors import Conflict, ValidationError
from tidal.models import TaskEvent, UsageRecord
from tidal.ports import (
    AuditRepo,
    EventSink,
    JobLauncher,
    MetricsSource,
    QueueRepo,
    TaskRepo,
    TenantRepo,
    UsageRepo,
)
from tidal.statemachine import TaskState


def test_memory_repos__satisfy_protocols():
    assert isinstance(MemoryTaskRepo(), TaskRepo)
    assert isinstance(MemoryQueueRepo(), QueueRepo)
    assert isinstance(MemoryTenantRepo(), TenantRepo)
    assert isinstance(MemoryAuditRepo(), AuditRepo)
    assert isinstance(MemoryUsageRepo(), UsageRepo)
    assert isinstance(MemoryEventSink(), EventSink)
    assert isinstance(RecordingJobLauncher(), JobLauncher)
    assert isinstance(StaticMetricsSource({}), MetricsSource)


@pytest.mark.asyncio
async def test_task_repo__save_get_roundtrip(task_repo):
    task = make_task()
    await task_repo.save(task)
    assert await task_repo.get(task.id) == task
    assert await task_repo.get("missing") is None


@pytest.mark.asyncio
async def test_task_repo__upsert_newer_updated_at(task_repo):
    task = make_task()
    await task_repo.save(task)
    newer = task.with_checkpoint("s3://x", 1, FIXED_NOW + timedelta(seconds=1))
    await task_repo.save(newer)
    assert (await task_repo.get(task.id)).checkpoint_step == 1


@pytest.mark.asyncio
async def test_task_repo__stale_update__conflict(task_repo):
    task = make_task()
    await task_repo.save(task)
    stale = make_task(updated_at=FIXED_NOW - timedelta(seconds=1))
    with pytest.raises(Conflict):
        await task_repo.save(stale)


@pytest.mark.asyncio
async def test_task_repo__equal_updated_at__idempotent(task_repo):
    task = make_task()
    await task_repo.save(task)
    await task_repo.save(task)


@pytest.mark.asyncio
async def test_task_repo__idempotency_lookup_and_conflict(task_repo):
    first = make_task(id="a" * 32, idempotency_key="key-1")
    await task_repo.save(first)
    found = await task_repo.by_idempotency("tenant-1", "key-1")
    assert found == first
    assert await task_repo.by_idempotency("tenant-1", "other") is None
    duplicate = make_task(id="b" * 32, idempotency_key="key-1")
    with pytest.raises(Conflict):
        await task_repo.save(duplicate)


@pytest.mark.asyncio
async def test_task_repo__list_filters_paginates_and_counts(task_repo):
    for i in range(5):
        tenant = "tenant-1" if i < 4 else "tenant-2"
        state = TaskState.RUNNING if i % 2 == 0 else TaskState.QUEUED
        await task_repo.save(
            make_task(
                id=f"task-{i}",
                tenant_id=tenant,
                state=state,
                created_at=FIXED_NOW + timedelta(seconds=i),
                updated_at=FIXED_NOW + timedelta(seconds=i),
            )
        )
    page, total = await task_repo.list("tenant-1", None, 1, 2)
    assert total == 4
    assert len(page) == 2
    assert page[0].id == "task-3"  # newest first
    running, total_running = await task_repo.list(None, TaskState.RUNNING, 1, 10)
    assert total_running == 3
    assert all(t.state is TaskState.RUNNING for t in running)
    with pytest.raises(ValidationError):
        await task_repo.list(None, None, 0, 10)
    with pytest.raises(ValidationError):
        await task_repo.list(None, None, 1, 0)


@pytest.mark.asyncio
async def test_task_repo__count_running_only_running(task_repo):
    await task_repo.save(make_task(id="r1", state=TaskState.RUNNING))
    await task_repo.save(make_task(id="r2", state=TaskState.RUNNING))
    await task_repo.save(make_task(id="a1", state=TaskState.ADMITTED))
    assert await task_repo.count_running("tenant-1") == 2
    assert await task_repo.count_running("tenant-2") == 0


@pytest.mark.asyncio
async def test_task_repo__concurrent_saves__all_persisted():
    repo = MemoryTaskRepo()
    tasks = [make_task(id=f"task-{i}") for i in range(50)]
    await asyncio.gather(*(repo.save(task) for task in tasks))
    assert len((await repo.list(None, None, 1, 100))[0]) == 50


@pytest.mark.asyncio
async def test_queue_repo__enqueue_dequeue_depth(queue_repo):
    entry = make_entry()
    await queue_repo.enqueue(entry)
    assert await queue_repo.depth() == {GLOBAL_DEPTH_KEY: 1, "tenant-1": 1}
    batch = await queue_repo.dequeue_batch(10, frozenset())
    assert batch == [entry]
    assert await queue_repo.depth() == {GLOBAL_DEPTH_KEY: 0}
    assert await queue_repo.position(entry.task_id) == 0


@pytest.mark.asyncio
async def test_queue_repo__duplicate_enqueue__conflict(queue_repo):
    await queue_repo.enqueue(make_entry())
    with pytest.raises(Conflict):
        await queue_repo.enqueue(make_entry())


@pytest.mark.asyncio
async def test_queue_repo__priority_and_fifo_order(queue_repo):
    await queue_repo.enqueue(make_entry(task_id="low", priority=10, enqueue_seq=1))
    await queue_repo.enqueue(make_entry(task_id="high", priority=90, enqueue_seq=2))
    await queue_repo.enqueue(make_entry(task_id="high2", priority=90, enqueue_seq=3))
    batch = await queue_repo.dequeue_batch(3, frozenset())
    assert [e.task_id for e in batch] == ["high", "high2", "low"]


@pytest.mark.asyncio
async def test_queue_repo__exclude_tenants(queue_repo):
    await queue_repo.enqueue(make_entry(task_id="a", tenant_id="tenant-1"))
    await queue_repo.enqueue(make_entry(task_id="b", tenant_id="tenant-2"))
    batch = await queue_repo.dequeue_batch(10, frozenset({"tenant-1"}))
    assert [e.task_id for e in batch] == ["b"]


@pytest.mark.asyncio
async def test_queue_repo__two_phase_sampling_includes_quiet_tenant(queue_repo):
    for i in range(100):
        await queue_repo.enqueue(
            make_entry(task_id=f"loud-{i}", tenant_id="loud", enqueue_seq=1000 + i)
        )
    await queue_repo.enqueue(
        make_entry(task_id="quiet", tenant_id="quiet", enqueue_seq=5000)
    )
    batch = await queue_repo.dequeue_batch(2, frozenset())
    assert {e.tenant_id for e in batch} == {"loud", "quiet"}


@pytest.mark.asyncio
async def test_queue_repo__concurrent_dequeue__no_duplicates():
    repo = MemoryQueueRepo()
    for i in range(50):
        await repo.enqueue(make_entry(task_id=f"task-{i}", enqueue_seq=i))
    batches = await asyncio.gather(
        *(repo.dequeue_batch(5, frozenset()) for _ in range(10))
    )
    ids = [entry.task_id for batch in batches for entry in batch]
    assert len(ids) == 50
    assert len(set(ids)) == 50


@pytest.mark.asyncio
async def test_queue_repo__claim_expiry__redelivers():
    now = FIXED_NOW
    clock = lambda: now  # noqa: E731
    repo = MemoryQueueRepo(clock=clock, claim_lease_s=30)
    await repo.enqueue(make_entry())
    first = await repo.dequeue_batch(1, frozenset())
    assert len(first) == 1
    # Still claimed: not visible.
    assert await repo.dequeue_batch(1, frozenset()) == []
    now = FIXED_NOW + timedelta(seconds=31)
    second = await repo.dequeue_batch(1, frozenset())
    assert len(second) == 1


@pytest.mark.asyncio
async def test_queue_repo__run_after__delayed_visibility():
    now = FIXED_NOW
    clock = lambda: now  # noqa: E731
    repo = MemoryQueueRepo(clock=clock)
    entry = make_entry(run_after=FIXED_NOW + timedelta(minutes=5))
    await repo.enqueue(entry)
    assert await repo.dequeue_batch(10, frozenset()) == []
    now = FIXED_NOW + timedelta(minutes=6)
    assert len(await repo.dequeue_batch(10, frozenset())) == 1


@pytest.mark.asyncio
async def test_queue_repo__requeue__preserves_order_and_releases_claim(queue_repo):
    entry = make_entry(task_id="x", enqueue_seq=42)
    await queue_repo.enqueue(entry)
    [claimed] = await queue_repo.dequeue_batch(1, frozenset())
    await queue_repo.requeue(claimed)
    [again] = await queue_repo.dequeue_batch(1, frozenset())
    assert again.enqueue_seq == 42
    assert again.queued_at == entry.queued_at


@pytest.mark.asyncio
async def test_queue_repo__position__global_ranking(queue_repo):
    await queue_repo.enqueue(make_entry(task_id="a", priority=10, enqueue_seq=1))
    await queue_repo.enqueue(make_entry(task_id="b", priority=90, enqueue_seq=2))
    await queue_repo.enqueue(make_entry(task_id="c", priority=90, enqueue_seq=3))
    assert await queue_repo.position("b") == 1
    assert await queue_repo.position("c") == 2
    assert await queue_repo.position("a") == 3
    assert await queue_repo.position("missing") == 0


@pytest.mark.asyncio
async def test_tenant_repo__save_get_list_by_owner(tenant_repo):
    tenant = make_tenant()
    await tenant_repo.save(tenant)
    assert await tenant_repo.get(tenant.id) == tenant
    assert await tenant_repo.get("missing") is None
    assert await tenant_repo.by_owner("u-1") == [tenant]
    assert await tenant_repo.by_owner("nobody") == []
    await tenant_repo.save(make_tenant(id="tenant-2", owner_uid="u-1"))
    page, total = await tenant_repo.list(1, 1)
    assert total == 2
    assert len(page) == 1


@pytest.mark.asyncio
async def test_usage_repo__daily_totals(usage_repo):
    day = FIXED_NOW.date()
    await usage_repo.record(
        UsageRecord(tenant_id="tenant-1", task_id="t1", ts=FIXED_NOW, tokens=100, cpu_seconds=2.0)
    )
    await usage_repo.record(
        UsageRecord(
            tenant_id="tenant-1",
            task_id="t2",
            ts=FIXED_NOW + timedelta(hours=1),
            tokens=50,
            cpu_seconds=1.5,
        )
    )
    await usage_repo.record(
        UsageRecord(
            tenant_id="tenant-2",
            task_id="t3",
            ts=FIXED_NOW,
            tokens=999,
            cpu_seconds=9.0,
        )
    )
    totals = await usage_repo.daily_totals("tenant-1", day)
    assert totals.tenant_id == "tenant-1"
    assert totals.task_id == AGGREGATE_TASK_ID
    assert totals.tokens == 150
    assert totals.cpu_seconds == pytest.approx(3.5)
    empty = await usage_repo.daily_totals("tenant-1", date(2026, 1, 1))
    assert empty.tokens == 0 and empty.cpu_seconds == 0.0


@pytest.mark.asyncio
async def test_event_sink__publish_appends():
    sink = MemoryEventSink()
    event = TaskEvent(
        task_id="t1",
        from_state=TaskState.QUEUED,
        to_state=TaskState.ADMITTED,
        ts=FIXED_NOW,
    )
    await sink.publish(event)
    assert sink.events == [event]


@pytest.mark.asyncio
async def test_recording_launcher__returns_job_name_and_records():
    launcher = RecordingJobLauncher()
    task = make_task()
    tenant = make_tenant()
    name = await launcher.launch(task, tenant)
    assert name == f"tidal-{task.id[:8]}"
    await launcher.signal_drain(name)
    await launcher.cancel(name)
    assert launcher.launched == [(task, tenant)]
    assert launcher.drained == [name]
    assert launcher.cancelled == [name]


@pytest.mark.asyncio
async def test_static_metrics_source__returns_copy():
    source = StaticMetricsSource({"ttft": 0.5})
    signals = await source.query_signals()
    signals["ttft"] = 99.0
    assert await source.query_signals() == {"ttft": 0.5}


@pytest.mark.asyncio
async def test_memory_audit_repo__missing_entry_id__validation(audit_repo):
    with pytest.raises(ValidationError):
        await audit_repo.query(None, 0, 10)


def test_memory_queue__non_positive_claim_lease__validation():
    with pytest.raises(ValidationError):
        MemoryQueueRepo(claim_lease_s=0)


@pytest.mark.asyncio
async def test_memory_queue__non_positive_limit__empty(queue_repo):
    await queue_repo.enqueue(make_entry())
    assert await queue_repo.dequeue_batch(0, frozenset()) == []


@pytest.mark.asyncio
async def test_memory_tenant_repo__invalid_pagination(tenant_repo):
    with pytest.raises(ValidationError):
        await tenant_repo.list(0, 10)
