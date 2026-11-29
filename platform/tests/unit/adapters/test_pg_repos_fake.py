"""PG repository logic tests using a recording fake AsyncSession.

These complement the live-PG integration tests (which auto-skip when Docker
or ``TIDAL_TEST_PG_DSN`` is unavailable) and catch wiring/statement bugs.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from tests.conftest import FIXED_NOW, make_audit_entry, make_entry, make_task, make_tenant
from tidal.adapters import pg
from tidal.errors import Conflict, NotFound, UpstreamError, ValidationError
from tidal.models import AuditEntry, TaskEvent, UsageRecord
from tidal.statemachine import TaskState


class FakeResult:
    def __init__(
        self,
        rows: list[Any] | None = None,
        *,
        scalar: Any = None,
        rowcount: int = 1,
    ) -> None:
        self._rows = list(rows or [])
        self._scalar = scalar
        self.rowcount = rowcount

    def mappings(self) -> FakeResult:
        return self

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one(self) -> Any:
        return self._rows[0]


class FakeSession:
    def __init__(
        self,
        *,
        results: list[Any] | None = None,
        scalars: list[Any] | None = None,
        get_objects: list[Any] | None = None,
    ) -> None:
        self.results = list(results or [])
        self.scalars = list(scalars or [])
        self.get_objects = list(get_objects or [])
        self.executed: list[tuple[Any, Any]] = []
        self.scalar_calls: list[Any] = []
        self.added: list[Any] = []
        self.flushed = False

    async def execute(self, statement: Any, params: Any = None) -> FakeResult:
        self.executed.append((statement, params))
        result = self.results.pop(0) if self.results else FakeResult()
        if isinstance(result, Exception):
            raise result
        return result

    async def scalar(self, statement: Any, params: Any = None) -> Any:
        self.scalar_calls.append(statement)
        value = self.scalars.pop(0) if self.scalars else None
        if isinstance(value, Exception):
            raise value
        return value

    async def get(self, model: Any, primary_key: str) -> Any:
        return self.get_objects.pop(0) if self.get_objects else None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed = True


def task_ns(task):
    return SimpleNamespace(**pg.task_to_values(task))


def tenant_ns(tenant):
    return SimpleNamespace(**pg.tenant_to_values(tenant))


def audit_ns(entry):
    return SimpleNamespace(**pg.audit_to_values(entry))


@pytest.fixture
def session():
    return FakeSession()


@pytest.mark.asyncio
async def test_task_repo__save_upsert_and_stale(session):
    repo = pg.PgTaskRepo(session_factory=None)  # type: ignore[arg-type]
    task = make_task()
    session.results.append(FakeResult(rows=[("id",)]))
    await repo.save(task, session=session)
    assert "ON CONFLICT" in str(session.executed[0][0])
    assert session.executed[0][1] is None

    stale_session = FakeSession(results=[FakeResult(rows=[])])
    with pytest.raises(Conflict):
        await repo.save(task, session=stale_session)

    broken = FakeSession(results=[IntegrityError("stmt", {}, Exception("dup"))])
    with pytest.raises(Conflict):
        await repo.save(task, session=broken)


@pytest.mark.asyncio
async def test_task_repo__get_by_idempotency_list_count(session):
    repo = pg.PgTaskRepo(session_factory=None)  # type: ignore[arg-type]
    task = make_task(state=TaskState.QUEUED)
    session.get_objects.append(task_ns(task))
    assert await repo.get(task.id, session=session) == task

    lookup = FakeSession(results=[FakeResult(rows=[task_ns(task)])])
    assert await repo.by_idempotency("tenant-1", "key", session=lookup) == task

    listing = FakeSession(
        scalars=[1], results=[FakeResult(rows=[task_ns(task)])]
    )
    tasks, total = await repo.list("tenant-1", TaskState.QUEUED, 1, 10, session=listing)
    assert total == 1 and tasks == [task]
    with pytest.raises(ValidationError):
        await repo.list(None, None, 0, 10, session=listing)

    counted = FakeSession(scalars=[2])
    assert await repo.count_running("tenant-1", session=counted) == 2


@pytest.mark.asyncio
async def test_queue_repo__two_phase_dequeue(session):
    repo = pg.PgQueueRepo(session_factory=None)  # type: ignore[arg-type]
    head = {**make_entry(task_id="head", tenant_id="a").model_dump(), "id": 1}
    fill = {**make_entry(task_id="fill", tenant_id="b").model_dump(), "id": 2}
    session.results.extend([FakeResult(rows=[head]), FakeResult(rows=[fill])])
    batch = await repo.dequeue_batch(2, frozenset({"blocked"}), session=session)
    assert [entry.task_id for entry in batch] == ["head", "fill"]
    heads_params = session.executed[0][1]
    fill_params = session.executed[1][1]
    assert heads_params["limit"] == 2
    assert fill_params["limit"] == 1
    assert heads_params["exclude"] == ["blocked"]


@pytest.mark.asyncio
async def test_queue_repo__position_depth_requeue_reclaim(session):
    repo = pg.PgQueueRepo(session_factory=None)  # type: ignore[arg-type]
    session.scalars.append(3)
    assert await repo.position("t1", session=session) == 3

    depth_session = FakeSession(
        results=[FakeResult(rows=[(None, 5), ("tenant-1", 3)])]
    )
    assert await repo.depth(session=depth_session) == {
        "__global__": 5,
        "tenant-1": 3,
    }

    requeue_session = FakeSession(results=[FakeResult(rowcount=1)])
    await repo.requeue(make_entry(), session=requeue_session)
    assert "queue_entries" in str(requeue_session.executed[0][0])

    missing = FakeSession(results=[FakeResult(rowcount=0)])
    with pytest.raises(NotFound):
        await repo.requeue(make_entry(), session=missing)

    reclaim = FakeSession(results=[FakeResult(rowcount=2)])
    assert await repo.reclaim_expired(session=reclaim) == 2


@pytest.mark.asyncio
async def test_queue_repo__enqueue_conflict(session):
    repo = pg.PgQueueRepo(session_factory=None)  # type: ignore[arg-type]
    await repo.enqueue(make_entry(), session=session)
    assert session.added
    class DuplicateSession(FakeSession):
        async def flush(self) -> None:
            raise IntegrityError("stmt", {}, Exception("dup"))

    with pytest.raises(Conflict):
        await repo.enqueue(make_entry(), session=DuplicateSession())
    with pytest.raises(ValidationError):
        pg.PgQueueRepo(session_factory=None, claim_lease_s=0)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_tenant_repo__get_save_list_by_owner(session):
    repo = pg.PgTenantRepo(session_factory=None)  # type: ignore[arg-type]
    tenant = make_tenant()
    session.get_objects.append(tenant_ns(tenant))
    assert await repo.get(tenant.id, session=session) == tenant
    assert await repo.get("missing", session=session) is None

    await repo.save(tenant, session=session)
    assert "ON CONFLICT" in str(session.executed[0][0])

    listing = FakeSession(
        scalars=[1], results=[FakeResult(rows=[tenant_ns(tenant)])]
    )
    tenants, total = await repo.list(1, 10, session=listing)
    assert total == 1 and tenants == [tenant]

    owned = FakeSession(results=[FakeResult(rows=[tenant_ns(tenant)])])
    assert await repo.by_owner("u-1", session=owned) == [tenant]


@pytest.mark.asyncio
async def test_audit_repo__append_query_verify(session):
    repo = pg.PgAuditRepo(session_factory=None)  # type: ignore[arg-type]
    entry = make_audit_entry()
    session.scalars.append(None)
    digest = await repo.append(entry, session=session)
    stored = session.added[0]
    assert stored.prev_hash == pg.GENESIS_HASH
    assert stored.hash == digest

    queried = FakeSession(
        scalars=[1], results=[FakeResult(rows=[audit_ns(entry_with_hash(entry, pg.GENESIS_HASH))])]
    )
    entries, total = await repo.query("tenant-1", 1, 10, session=queried)
    assert total == 1 and entries[0].entry_id == entry.entry_id

    verified = FakeSession(
        results=[FakeResult(rows=[audit_ns(entry_with_hash(entry, pg.GENESIS_HASH))])]
    )
    assert await repo.verify_chain(session=verified) is True

    mismatch = FakeSession(scalars=["f" * 64])
    with pytest.raises(Conflict):
        await repo.append(entry.model_copy(update={"prev_hash": "a" * 64}), session=mismatch)


def entry_with_hash(entry: AuditEntry, prev: str) -> AuditEntry:
    from tidal.audit import entry_with_hash as prepare

    return prepare(entry, prev)


@pytest.mark.asyncio
async def test_usage_and_event_repos(session):
    usage = pg.PgUsageRepo(session_factory=None)  # type: ignore[arg-type]
    record = UsageRecord(
        tenant_id="t", task_id="a", ts=FIXED_NOW, tokens=10, cpu_seconds=1.5
    )
    await usage.record(record, session=session)
    assert session.added

    totals_session = FakeSession(results=[FakeResult(rows=[(10, 10, 0, 1.5)])])
    totals = await usage.daily_totals("t", FIXED_NOW.date(), session=totals_session)
    assert totals.tokens == 10
    assert totals.tokens_in == 10
    assert totals.tokens_out == 0
    assert totals.cpu_seconds == pytest.approx(1.5)

    sink = pg.PgEventSink(session_factory=None)  # type: ignore[arg-type]
    event = TaskEvent(
        task_id="a",
        from_state=TaskState.RUNNING,
        to_state=TaskState.SUCCEEDED,
        ts=FIXED_NOW,
    )
    await sink.publish(event, session=session)
    stored_event = session.added[-1]
    assert stored_event.to_state == "SUCCEEDED"

    class BrokenSession(FakeSession):
        async def flush(self) -> None:
            raise SQLAlchemyError("boom")

    with pytest.raises(UpstreamError):
        await sink.publish(event, session=BrokenSession())

@pytest.mark.asyncio
async def test_task_repo__missing_paths_and_limit_validation():
    repo = pg.PgTaskRepo(session_factory=None)  # type: ignore[arg-type]
    assert await repo.get("missing", session=FakeSession()) is None
    lookup = FakeSession(results=[FakeResult(rows=[])])
    assert await repo.by_idempotency("t", "k", session=lookup) is None
    with pytest.raises(ValidationError):
        await repo.list(None, None, 1, 0, session=lookup)


@pytest.mark.asyncio
async def test_queue_repo__run_after_enqueue_and_zero_limit():
    repo = pg.PgQueueRepo(session_factory=None)  # type: ignore[arg-type]
    session = FakeSession()
    await repo.enqueue(make_entry(run_after=FIXED_NOW), session=session)
    assert session.added[0].run_after == FIXED_NOW
    assert await repo.dequeue_batch(0, frozenset(), session=session) == []


@pytest.mark.asyncio
async def test_audit_repo__duplicate_entry_conflict():
    repo = pg.PgAuditRepo(session_factory=None)  # type: ignore[arg-type]

    class DuplicateAuditSession(FakeSession):
        async def flush(self) -> None:
            raise IntegrityError("stmt", {}, Exception("dup"))

    with pytest.raises(Conflict):
        await repo.append(make_audit_entry(), session=DuplicateAuditSession())


@pytest.mark.asyncio
async def test_pg_base__own_session_scope_is_used():
    class _Ctx:
        def __init__(self, session):
            self._session = session

        async def __aenter__(self):
            return self._session

        async def __aexit__(self, *args):
            return False

    class _Begin:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    class OwnSession(FakeSession):
        def begin(self):
            return _Begin()

    tenant = make_tenant()
    factory = lambda: _Ctx(OwnSession(get_objects=[tenant_ns(tenant)]))  # noqa: E731
    repo = pg.PgTenantRepo(factory)  # type: ignore[arg-type]
    assert await repo.get(tenant.id) == tenant


@pytest.mark.asyncio
async def test_engine_helpers_construct_without_connecting():
    engine = pg.create_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")
    factory = pg.create_session_factory(engine)
    assert factory is not None
    await engine.dispose()
