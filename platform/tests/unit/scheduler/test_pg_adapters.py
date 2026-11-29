"""S-08: SQL constants and PG adapter behaviour with a recording session."""

from __future__ import annotations

from datetime import timedelta

import pytest

from services.scheduler import sql
from services.scheduler.adapters.pg import PgSchedulerQueue, PgSchedulerTaskStore
from tests.conftest import FIXED_NOW, make_entry, make_task
from tidal.errors import Conflict, NotFound
from tidal.models import TaskState


class FakeResult:
    def __init__(self, *, rows=None, scalar=None, rowcount=0) -> None:
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = rowcount

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def scalar(self):
        return self._scalar


class FakeSession:
    def __init__(self, results) -> None:
        self._results = list(results)
        self.executes: list[tuple[object, dict]] = []
        self.committed = 0
        self.rolled_back = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, statement, params=None):
        self.executes.append((statement, params or {}))
        return self._results.pop(0) if self._results else FakeResult()

    async def scalar(self, statement, params=None):
        result = await self.execute(statement, params)
        return result.scalar()

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1


class FakeFactory:
    def __init__(self, *sessions: FakeSession) -> None:
        self._sessions = list(sessions)
        self.seen: list[FakeSession] = []

    def __call__(self):
        session = self._sessions[0] if len(self._sessions) == 1 else self._sessions.pop(0)
        self.seen.append(session)
        return session


class FakeTaskRepo:
    def __init__(self, tasks=None) -> None:
        self.tasks = {task.id: task for task in tasks or []}
        self.saved = []

    async def get(self, task_id):
        return self.tasks.get(task_id)

    async def save(self, task, *, session=None):
        self.saved.append(task)
        self.tasks[task.id] = task

    async def list(self, tenant_id, state, page, limit):
        return [], 0

    async def count_running(self, tenant_id):
        return 0


def queue_row(task_id="a" * 32):
    return {
        "id": 1,
        "task_id": task_id,
        "tenant_id": "tenant-1",
        "priority": 50,
        "deadline": None,
        "queued_at": FIXED_NOW,
        "enqueue_seq": 1000,
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "run_after": FIXED_NOW,
    }


def test_sql__dequeue_uses_skip_locked_and_run_after() -> None:
    for statement in (sql.DEQUEUE_HEADS_SQL, sql.DEQUEUE_FILL_SQL):
        text = str(statement)
        assert "FOR UPDATE SKIP LOCKED" in text
        assert "run_after <= now()" in text
        assert "exclude" in text


def test_sql__write_statements() -> None:
    assert "state = 'ADMITTED'" in str(sql.MARK_ADMITTED_SQL)
    assert "COALESCE" in str(sql.REQUEUE_TASK_SQL)
    assert "state = :expected_state" in str(sql.CAS_TASK_SQL)
    assert "INSERT INTO queue_entries" in str(sql.INSERT_QUEUE_SQL)
    assert "lease_owner" in str(sql.CAS_TASK_SQL)
    assert "lease_epoch" in str(sql.CAS_TASK_SQL)


def test_sql__requeue_never_downgrades_admitted_rows() -> None:
    """Unselected-candidate sweeps must not reset an ADMITTED queue row."""
    statement = str(sql.REQUEUE_ENTRY_SQL)
    assert "state IN ('QUEUED', 'CLAIMED')" in statement
    assert "lease_owner" in statement
    assert "deadline < :now" in str(sql.LIST_EXPIRED_SQL)
    assert "state IN ('RUNNING', 'ADMITTED')" in str(sql.COUNT_ACTIVE_SQL)


async def test_task_store__cas_success_updates_and_saves() -> None:
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    repo = FakeTaskRepo([task])
    session = FakeSession([FakeResult(rowcount=1)])
    store = PgSchedulerTaskStore(repo, FakeFactory(session))  # type: ignore[arg-type]
    result = await store.cas_transition(
        task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
    )
    assert result is not None
    assert result[0].state is TaskState.ADMITTED
    assert repo.saved[-1].state is TaskState.ADMITTED
    assert session.committed == 1
    statement, params = session.executes[0]
    assert "state = :expected_state" in str(statement)
    assert params["expected_state"] == "QUEUED"
    assert params["lease_owner"] is None


async def test_task_store__cas_passes_fence_token() -> None:
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    repo = FakeTaskRepo([task])
    session = FakeSession([FakeResult(rowcount=1)])
    store = PgSchedulerTaskStore(repo, FakeFactory(session))  # type: ignore[arg-type]
    result = await store.cas_transition(
        task.id,
        TaskState.QUEUED,
        TaskState.ADMITTED,
        FIXED_NOW,
        lease_owner="scheduler:7",
    )
    assert result is not None
    assert session.executes[0][1]["lease_owner"] == "scheduler:7"


async def test_task_store__count_active_and_expired_predicates() -> None:
    from tidal.adapters.pg_convert import task_to_values

    expired_task = make_task(
        id="e" * 32,
        state=TaskState.QUEUED,
        deadline=FIXED_NOW - timedelta(seconds=1),
    )
    repo = FakeTaskRepo([expired_task])
    session = FakeSession(
        [
            FakeResult(scalar=4),
            FakeResult(rows=[task_to_values(expired_task)]),
        ]
    )
    store = PgSchedulerTaskStore(repo, FakeFactory(session))  # type: ignore[arg-type]
    assert await store.count_active("tenant-1") == 4
    expired = await store.list_expired(FIXED_NOW, 10)
    assert [task.id for task in expired] == [expired_task.id]
    assert session.executes[1][1] == {"now": FIXED_NOW, "limit": 10}


async def test_task_store__cas_rowcount_zero__none() -> None:
    task = make_task(state=TaskState.QUEUED)
    repo = FakeTaskRepo([task])
    session = FakeSession([FakeResult(rowcount=0)])
    store = PgSchedulerTaskStore(repo, FakeFactory(session))  # type: ignore[arg-type]
    assert (
        await store.cas_transition(
            task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
        )
        is None
    )
    assert repo.saved == []
    assert session.rolled_back == 1


async def test_task_store__state_mismatch__no_sql() -> None:
    task = make_task(state=TaskState.RUNNING)
    repo = FakeTaskRepo([task])
    factory = FakeFactory()
    store = PgSchedulerTaskStore(repo, factory)  # type: ignore[arg-type]
    assert (
        await store.cas_transition(
            task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
        )
        is None
    )
    assert factory.seen == []


async def test_queue__enqueue_executes_insert_with_run_after() -> None:
    session = FakeSession([FakeResult(rowcount=1)])
    queue = PgSchedulerQueue(FakeFactory(session))  # type: ignore[arg-type]
    entry = make_entry(run_after=FIXED_NOW + timedelta(minutes=1))
    await queue.enqueue(entry)
    statement, params = session.executes[0]
    assert "INSERT INTO queue_entries" in str(statement)
    assert params["task_id"] == entry.task_id
    assert session.committed == 1


async def test_queue__enqueue_integrity_error__conflict() -> None:
    class BoomSession(FakeSession):
        async def execute(self, statement, params=None):
            raise __import__("sqlalchemy.exc", fromlist=["IntegrityError"]).IntegrityError(
                "stmt", {}, Exception("dup")
            )

    queue = PgSchedulerQueue(FakeFactory(BoomSession([])))
    with pytest.raises(Conflict):
        await queue.enqueue(make_entry())


async def test_queue__dequeue_two_phase_and_mapping() -> None:
    heads = [queue_row()]
    fill = [queue_row("b" * 32)]
    session = FakeSession(
        [
            FakeResult(rows=heads),
            FakeResult(rows=fill),
        ]
    )
    queue = PgSchedulerQueue(FakeFactory(session))  # type: ignore[arg-type]
    entries = await queue.dequeue_batch(4, frozenset({"tenant-x"}))
    assert [entry.task_id for entry in entries] == ["a" * 32, "b" * 32]
    assert len(session.executes) == 2
    _, params = session.executes[0]
    assert params["limit"] == 4
    assert params["exclude"] == ["tenant-x"]
    assert params["lease"] == 30.0


async def test_cas__adopts_database_timestamp_for_the_followup_upsert() -> None:
    """P0-1: the saved task carries the DB ``updated_at`` returned by the CAS."""

    db_now = FIXED_NOW + timedelta(seconds=5)
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    repo = FakeTaskRepo([task])
    session = FakeSession(
        [FakeResult(rows=[{"updated_at": db_now}], rowcount=1)]
    )
    store = PgSchedulerTaskStore(repo, FakeFactory(session))  # type: ignore[arg-type]
    result = await store.cas_transition(
        task.id, TaskState.QUEUED, TaskState.ADMITTED, FIXED_NOW
    )
    assert result is not None
    assert repo.saved[-1].updated_at == db_now
    assert result[1].ts == db_now
    assert "RETURNING updated_at" in str(sql.CAS_TASK_SQL)
    assert "GREATEST(now()" in str(sql.CAS_TASK_SQL)


async def test_batch_counts_get_many_and_usage_are_single_queries() -> None:
    """P2-7/P1-8: grouped counts and batched candidate/usage fetches."""

    from tidal.adapters.pg_convert import task_to_values

    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    row = task_to_values(task)
    session = FakeSession(
        [
            FakeResult(rows=[{"tenant_id": "tenant-1", "active": 3}]),
            FakeResult(rows=[{"tenant_id": "tenant-1", "active": 2}]),
            FakeResult(rows=[row]),
            FakeResult(
                rows=[
                    {
                        "tenant_id": "tenant-1",
                        "cpu_seconds": 3600.0,
                        "tokens": 42,
                    }
                ]
            ),
            FakeResult(rows=[{"org_unit_id": "ou-1", "concurrent": 2, "cpu_seconds": 3600.0, "tokens": 5}]),
        ]
    )
    store = PgSchedulerTaskStore(FakeTaskRepo(), FakeFactory(session))  # type: ignore[arg-type]
    assert await store.count_active_by_tenant(["tenant-1"]) == {"tenant-1": 3}
    assert await store.count_running_by_tenant(["tenant-1"]) == {"tenant-1": 2}
    fetched = await store.get_many([task.id])
    assert fetched[task.id].id == task.id
    usage = await store.usage_today(["tenant-1"], FIXED_NOW, FIXED_NOW)
    assert usage["tenant-1"].tokens == 42
    assert usage["tenant-1"].cpu_seconds == 3600.0
    units = await store.usage_by_org_unit(FIXED_NOW)
    assert units["ou-1"].concurrent == 2
    assert units["ou-1"].cpu_hours == 1.0
    assert len(session.executes) == 5, "each batch helper is one round trip"


def test_sql__fair_heads_order_by_oldest_tenant_work() -> None:
    """P2-6: deterministic tenant fairness when active tenants exceed limit."""

    statement = str(sql.DEQUEUE_HEADS_SQL)
    assert "GROUP BY q.tenant_id" in statement
    assert "ORDER BY t.oldest ASC, t.tenant_id ASC" in statement


def test_sql__requeue_task_has_state_guard() -> None:
    """P2-12: only QUEUED/CLAIMED queue rows can be reopened."""

    assert "state IN ('QUEUED', 'CLAIMED')" in str(sql.REQUEUE_TASK_SQL)


async def test_queue__dequeue_zero_limit_and_full_heads_skip_fill() -> None:
    queue = PgSchedulerQueue(FakeFactory())  # type: ignore[arg-type]
    assert await queue.dequeue_batch(0, frozenset()) == []
    session = FakeSession([FakeResult(rows=[queue_row()])])
    queue = PgSchedulerQueue(FakeFactory(session))  # type: ignore[arg-type]
    assert len(await queue.dequeue_batch(1, frozenset())) == 1
    assert len(session.executes) == 1


async def test_queue__dequeue_commits_claim_lease() -> None:
    """CLAIMED/lease writes must survive session close (no duplicate claims)."""

    session = FakeSession([FakeResult(rows=[queue_row()])])
    queue = PgSchedulerQueue(FakeFactory(session))  # type: ignore[arg-type]
    await queue.dequeue_batch(1, frozenset(), lease_owner="scheduler:9")
    assert session.committed == 1
    assert session.executes[0][1]["owner"] == "scheduler:9"


async def test_queue__position_depth_requeue_complete_reclaim() -> None:
    session = FakeSession(
        [
            FakeResult(scalar=3),
            FakeResult(rows=[("tenant-1", 2), (None, 5)]),
            FakeResult(rowcount=0),
            FakeResult(rowcount=1),
            FakeResult(rowcount=1),
            FakeResult(rowcount=7),
        ]
    )
    queue = PgSchedulerQueue(FakeFactory(session))  # type: ignore[arg-type]
    assert await queue.position("a") == 3
    assert await queue.depth() == {"__global__": 5, "tenant-1": 2}
    with pytest.raises(NotFound):
        await queue.requeue(make_entry())
    assert await queue.requeue_task("a", run_after=FIXED_NOW) is True
    await queue.complete("a")
    assert await queue.reclaim_expired() == 7