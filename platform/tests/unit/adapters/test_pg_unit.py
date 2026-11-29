"""Unit tests for the PG adapter that do not need a live database.

Live-database tests live at the bottom of this module behind the
``integration`` marker and ``TIDAL_TEST_PG_DSN``.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from tests.conftest import FIXED_NOW, make_task
from tidal.adapters import pg
from tidal.adapters.pg_schema import (
    AuditLogRow,
    Base,
    GateStateRow,
    QueueEntryRow,
    TaskEventRow,
    TaskRow,
    TenantRow,
    UsageRecordRow,
    event_partition_name,
    next_month,
)
from tidal.models import TaskType
from tidal.statemachine import TaskState


def test_metadata__all_contract_tables_present():
    assert set(Base.metadata.tables) == {
        "tenants",
        "tasks",
        "queue_entries",
        "task_events",
        "usage_records",
        "audit_log",
        "gate_state",
    }
    assert TenantRow.__tablename__ == "tenants"
    assert TaskRow.__tablename__ == "tasks"
    assert QueueEntryRow.__tablename__ == "queue_entries"
    assert TaskEventRow.__tablename__ == "task_events"
    assert UsageRecordRow.__tablename__ == "usage_records"
    assert AuditLogRow.__tablename__ == "audit_log"
    assert GateStateRow.__tablename__ == "gate_state"


def test_tasks__columns_cover_domain_fields():
    columns = set(TaskRow.__table__.columns.keys())
    for name in [
        "id",
        "tenant_id",
        "owner_uid",
        "task_type",
        "title",
        "params",
        "priority",
        "deadline",
        "idempotency_key",
        "state",
        "attempts",
        "max_attempts",
        "checkpoint_uri",
        "checkpoint_step",
        "result_uri",
        "error",
        "est_cpu",
        "est_mem_gb",
        "est_duration_s",
        "tokens_used",
        "cpu_seconds",
        "lease_owner",
        "lease_epoch",
        "lease_expires_at",
        "created_at",
        "updated_at",
        "queued_at",
        "started_at",
        "finished_at",
        "version",
    ]:
        assert name in columns, name


def test_tasks__idempotency_unique_partial_index():
    indexes = {index.name: index for index in TaskRow.__table__.indexes}
    assert "uq_tasks_idem" in indexes
    index = indexes["uq_tasks_idem"]
    assert index.unique is True
    assert "tenant_id" in {column.name for column in index.columns}


def test_queue__claim_indexes_present():
    indexes = {index.name for index in QueueEntryRow.__table__.indexes}
    assert {"idx_queue_claim", "idx_queue_tenant_ready", "idx_queue_claim_expiry"} <= indexes


def test_task_events__partition_by_range_ts():
    ddl = str(
        CreateTable(TaskEventRow.__table__).compile(dialect=postgresql.dialect())
    )
    assert "PARTITION BY RANGE (ts)" in ddl


def test_event_partition__naming_and_month_rollover():
    assert event_partition_name(date(2026, 11, 1)) == "task_events_2026_11"
    assert event_partition_name(date(2026, 12, 1)) == "task_events_2026_12"
    assert next_month(date(2026, 12, 1)) == date(2027, 1, 1)


def test_dequeue_sql__contains_skip_locked_and_fairness_filters():
    for sql in (pg.DEQUEUE_HEADS_SQL, pg.DEQUEUE_FILL_SQL):
        rendered = str(sql)
        assert "FOR UPDATE SKIP LOCKED" in rendered
        assert "run_after <= now()" in rendered
        assert "tenant_id <> ALL" in rendered
    assert "LATERAL" in str(pg.DEQUEUE_HEADS_SQL)
    assert "LATERAL" not in str(pg.DEQUEUE_FILL_SQL)


def test_reclaim_and_position_sql__contract():
    assert "claim_expires_at < now()" in str(pg.RECLAIM_SQL)
    assert "SKIP LOCKED" in str(pg.RECLAIM_SQL)
    assert "GROUPING SETS" in str(pg.DEPTH_SQL)
    assert "count(*) + 1" in str(pg.POSITION_SQL)


def test_task_conversion__roundtrip():
    task = make_task(
        state=TaskState.QUEUED,
        idempotency_key="idem",
        priority=77,
        attempts=2,
    )
    values = pg.task_to_values(task)
    assert values["state"] == "QUEUED"
    assert values["task_type"] == TaskType.CODE_DEV.value
    restored = pg.task_from_mapping(values)
    assert restored == task


def test_queue_conversion__mapping():
    mapping = {
        "id": 1,
        "task_id": "t1",
        "tenant_id": "tenant-1",
        "priority": 50,
        "deadline": None,
        "queued_at": FIXED_NOW,
        "enqueue_seq": 1000,
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "run_after": FIXED_NOW,
    }
    entry = pg.queue_entry_from_mapping(mapping)
    assert entry.task_id == "t1"
    assert entry.enqueue_seq == 1000
    assert entry.run_after == FIXED_NOW


def test_tenant_conversion__roundtrip():
    from tests.conftest import make_tenant

    tenant = make_tenant()
    values = pg.tenant_to_values(tenant)
    assert values["kind"] == "employee"
    restored = pg.tenant_from_mapping(values)
    assert restored == tenant


def test_audit_conversion__roundtrip():
    from tests.conftest import make_audit_entry

    entry = make_audit_entry()
    values = pg.audit_to_values(entry)
    restored = pg.audit_from_mapping({**values, "id": 1})
    assert restored.entry_id == entry.entry_id




# ---------------------------------------------------------------------------
# Live PostgreSQL integration (skipped unless TIDAL_TEST_PG_DSN is set)
# ---------------------------------------------------------------------------

PG_DSN = os.environ.get("TIDAL_TEST_PG_DSN")
requires_pg = pytest.mark.skipif(not PG_DSN, reason="TIDAL_TEST_PG_DSN not set")


@pytest.fixture
async def pg_env():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(PG_DSN, pool_pre_ping=True)
    await pg.create_schema(engine, reference=FIXED_NOW)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE audit_log, usage_records, task_events, queue_entries, "
                "tasks, tenants, gate_state RESTART IDENTITY CASCADE"
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield engine, factory
    await engine.dispose()


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__task_repo_roundtrip_and_optimistic_lock(pg_env):
    _, factory = pg_env
    tenant_repo = pg.PgTenantRepo(factory)
    repo = pg.PgTaskRepo(factory)
    from tests.conftest import make_tenant

    await tenant_repo.save(make_tenant())
    task = make_task()
    await repo.save(task)
    assert await repo.get(task.id) == task
    newer = task.with_checkpoint("s3://x", 1, FIXED_NOW.replace(microsecond=1))
    await repo.save(newer)
    assert (await repo.get(task.id)).checkpoint_step == 1
    stale = make_task(updated_at=FIXED_NOW)
    with pytest.raises(pg.Conflict):
        await repo.save(stale)
    page, total = await repo.list("tenant-1", None, 1, 10)
    assert total == 1 and page[0].checkpoint_step == 1
    assert await repo.count_running("tenant-1") == 0


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__idempotency_unique_and_lookup(pg_env):
    _, factory = pg_env
    tenant_repo = pg.PgTenantRepo(factory)
    repo = pg.PgTaskRepo(factory)
    from tests.conftest import make_tenant

    await tenant_repo.save(make_tenant())
    first = make_task(id="a" * 32, idempotency_key="key-1")
    await repo.save(first)
    assert await repo.by_idempotency("tenant-1", "key-1") == first
    with pytest.raises(pg.Conflict):
        await repo.save(make_task(id="b" * 32, idempotency_key="key-1"))


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__queue_two_phase_position_depth_requeue(pg_env):
    _, factory = pg_env
    tenant_repo = pg.PgTenantRepo(factory)
    task_repo = pg.PgTaskRepo(factory)
    queue = pg.PgQueueRepo(factory)
    from tests.conftest import make_entry, make_tenant

    await tenant_repo.save(make_tenant(id="loud", owner_uid="u-loud", namespace="ns-loud"))
    await tenant_repo.save(make_tenant(id="quiet", owner_uid="u-quiet", namespace="ns-quiet"))
    for i in range(5):
        task = make_task(id=f"loud-{i}", tenant_id="loud")
        await task_repo.save(task)
        await queue.enqueue(make_entry(task_id=task.id, tenant_id="loud", enqueue_seq=1000 + i))
    quiet = make_task(id="quiet-0", tenant_id="quiet")
    await task_repo.save(quiet)
    await queue.enqueue(make_entry(task_id=quiet.id, tenant_id="quiet", enqueue_seq=5000))

    assert await queue.depth() == {"__global__": 6, "loud": 5, "quiet": 1}
    assert await queue.position("loud-0") == 1
    batch = await queue.dequeue_batch(2, frozenset())
    assert {entry.tenant_id for entry in batch} == {"loud", "quiet"}
    assert await queue.position("loud-0") == 0
    for entry in batch:
        await queue.requeue(entry)
    loud_id = next(entry.task_id for entry in batch if entry.tenant_id == "loud")
    quiet_id = next(entry.task_id for entry in batch if entry.tenant_id == "quiet")
    assert await queue.position(loud_id) == 1
    assert await queue.position(quiet_id) == 6


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__skip_locked_concurrent_dequeue_no_duplicates(pg_env):
    import asyncio

    _, factory = pg_env
    tenant_repo = pg.PgTenantRepo(factory)
    task_repo = pg.PgTaskRepo(factory)
    queue = pg.PgQueueRepo(factory)
    from tests.conftest import make_entry, make_tenant

    await tenant_repo.save(make_tenant())
    for i in range(50):
        task = make_task(id=f"task-{i:03d}")
        await task_repo.save(task)
        await queue.enqueue(make_entry(task_id=task.id, enqueue_seq=i))

    async def consume() -> list[str]:
        entries = await queue.dequeue_batch(5, frozenset())
        return [entry.task_id for entry in entries]

    batches = await asyncio.gather(*(consume() for _ in range(10)))
    ids = [task_id for batch in batches for task_id in batch]
    assert len(ids) == 50
    assert len(set(ids)) == 50


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__audit_chain_and_tamper_detection(pg_env):
    _, factory = pg_env
    repo = pg.PgAuditRepo(factory)
    from tests.conftest import make_audit_entry

    first = await repo.append(make_audit_entry(entry_id="e-1"))
    second = await repo.append(make_audit_entry(entry_id="e-2"))
    entries, total = await repo.query(None, 1, 10)
    assert total == 2
    assert entries[1].prev_hash == pg.GENESIS_HASH
    assert entries[0].prev_hash == first
    assert entries[0].hash == second
    assert await repo.verify_chain() is True
    async with factory() as session, session.begin():
        await session.execute(
            text("UPDATE audit_log SET payload = '{\"evil\": true}'::jsonb WHERE id = 1")
        )
    assert await repo.verify_chain() is False


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__usage_totals_and_event_sink(pg_env):
    _, factory = pg_env
    usage = pg.PgUsageRepo(factory)
    sink = pg.PgEventSink(factory)
    from tidal.models import TaskEvent, UsageRecord
    from tidal.statemachine import TaskState

    day = FIXED_NOW.date()
    await usage.record(
        UsageRecord(tenant_id="t", task_id="a", ts=FIXED_NOW, tokens=10, cpu_seconds=1.5)
    )
    await usage.record(
        UsageRecord(tenant_id="t", task_id="b", ts=FIXED_NOW, tokens=5, cpu_seconds=0.5)
    )
    totals = await usage.daily_totals("t", day)
    assert totals.tokens == 15
    assert totals.cpu_seconds == pytest.approx(2.0)
    event = TaskEvent(
        task_id="a",
        from_state=TaskState.RUNNING,
        to_state=TaskState.SUCCEEDED,
        ts=FIXED_NOW,
        actor="runner",
    )
    await sink.publish(event)
    async with factory() as session:
        count = await session.scalar(text("SELECT count(*) FROM task_events"))
    assert count == 1


@pytest.mark.integration
@requires_pg
@pytest.mark.asyncio
async def test_pg__create_schema_idempotent(pg_env):
    engine, _ = pg_env
    await pg.create_schema(engine)
    await pg.create_schema(engine)


def test_next_month__regular_month():
    assert next_month(date(2026, 11, 1)) == date(2026, 12, 1)


class _FakeConn:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement) -> None:
        self.statements.append(str(statement))


@pytest.mark.asyncio
async def test_ensure_event_partitions__rolling_months():
    from tidal.adapters.pg_schema import ensure_event_partitions

    conn = _FakeConn()
    await ensure_event_partitions(
        conn,
        reference=datetime(2026, 11, 15, tzinfo=UTC),
        months_ahead=1,
    )
    assert len(conn.statements) == 3
    assert "task_events_2026_11" in conn.statements[0]
    assert "task_events_2026_12" in conn.statements[1]
    assert "PARTITION OF task_events" in conn.statements[0]
    # P2-18: out-of-window events land in the catch-all partition.
    assert "task_events_default" in conn.statements[2]
    assert "DEFAULT" in conn.statements[2]

def test_task_events__id_sequence_not_identity():
    ddl = str(
        CreateTable(TaskEventRow.__table__).compile(dialect=postgresql.dialect())
    )
    assert "IDENTITY" not in ddl
    assert "nextval('task_events_id_seq')" in ddl
