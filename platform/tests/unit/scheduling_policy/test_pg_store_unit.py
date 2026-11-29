"""E7a: PG policy/live store SQL behaviour with a recording session."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from services.scheduler.adapters.pg_policy import PgLiveStore, PgPolicyStore
from tidal.errors import Conflict, ValidationError
from tidal.scheduling_policy import default_policy

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class FakeResult:
    def __init__(self, *, row=None, scalar=None, rowcount=0) -> None:
        self._row = row
        self._scalar = scalar
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self._row

    def scalar(self):
        return self._scalar


class FakeSession:
    def __init__(self, results) -> None:
        self._results = list(results)
        self.committed = 0
        self.rolled_back = 0
        self.executes: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, statement, params=None):
        self.executes.append(params or {})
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

    def __call__(self):
        return self._sessions.pop(0) if len(self._sessions) > 1 else self._sessions[0]


def _row(policy) -> dict:
    return {
        "id": policy.id,
        "version": policy.version,
        "updated_by": policy.updated_by,
        "updated_at": policy.updated_at,
        "payload": json.dumps(policy.model_dump(mode="json")),
    }


async def test_pg_policy_store__load_none_and_roundtrip() -> None:
    policy = default_policy(now=NOW, updated_by="admin")
    factory = FakeFactory(
        FakeSession([FakeResult(row=None)]),
        FakeSession([FakeResult(row=_row(policy))]),
        FakeSession([FakeResult(scalar=3)]),
    )
    store = PgPolicyStore(factory)
    # P2-10: an empty store means the built-in default policy is in force.
    loaded_default = await store.load()
    assert loaded_default is not None
    assert loaded_default.version == 1
    assert loaded_default.is_enforced is True
    loaded = await store.load()
    assert loaded is not None
    assert loaded.version == policy.version
    assert loaded.priority_bands[0].name == "P0"
    assert await store.version() == 3


async def test_pg_policy_store__save_and_stale_conflict() -> None:
    policy = default_policy(now=NOW)
    ok_session = FakeSession([FakeResult(rowcount=1)])
    stale_session = FakeSession([FakeResult(rowcount=0)])
    factory = FakeFactory(ok_session, stale_session)
    store = PgPolicyStore(factory)
    await store.save(policy)
    assert ok_session.committed == 1
    with pytest.raises(Conflict):
        await store.save(policy)
    assert stale_session.rolled_back == 1


async def test_pg_policy_store__rejects_foreign_id() -> None:
    store = PgPolicyStore(FakeFactory(FakeSession([])))
    policy = default_policy(now=NOW).model_copy(update={"id": "other"})
    with pytest.raises(ValidationError):
        await store.save(policy)


async def test_pg_live_store__roundtrip() -> None:
    read_session = FakeSession([FakeResult(scalar={"running": 2})])
    write_session = FakeSession([FakeResult()])
    store = PgLiveStore(
        FakeFactory(read_session, write_session, FakeSession([FakeResult(scalar=None)]))
    )
    assert await store.read() == {"running": 2}
    await store.write({"running": 3})
    assert write_session.committed == 1
    assert json.loads(write_session.executes[0]["payload"]) == {"running": 3}


async def test_pg_live_store__rejects_non_mapping_payload() -> None:
    store = PgLiveStore(FakeFactory(FakeSession([])))
    with pytest.raises(ValidationError):
        await store.write(["not", "a", "dict"])  # type: ignore[arg-type]