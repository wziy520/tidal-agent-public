"""PG self-service stores exercised through a recording fake AsyncSession."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from services.apiserver.repository.pg_selfservice import (
    PgMcpConfigStore,
    PgPatStore,
)
from tidal.errors import Conflict, NotFound
from tidal.selfservice import PersonalAccessToken, UserConnectorConfig

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class FakeResult:
    def __init__(self, rows=None, *, rowcount: int = 1, scalar=None) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount
        self._scalar = scalar

    def mappings(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def one_or_none(self):
        return self._rows[0] if self._rows else None

    def one(self):
        return self._rows[0]

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, *results) -> None:
        self.results = list(results)
        self.executed = []

    async def execute(self, statement, params=None):
        self.executed.append(statement)
        result = self.results.pop(0) if self.results else FakeResult()
        if isinstance(result, Exception):
            raise result
        return result


class _FakeScope:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    @asynccontextmanager
    async def _scope(self, _session):  # noqa: ANN001
        yield self.session


class FakePatStore(_FakeScope, PgPatStore):
    pass


class FakeConfigStore(_FakeScope, PgMcpConfigStore):
    pass


def pat_row(record: PersonalAccessToken) -> dict:
    return {
        "id": record.id,
        "owner_uid": record.owner_uid,
        "name": record.name,
        "token_hash": record.token_hash,
        "scopes": list(record.scopes),
        "tenant_id": record.tenant_id,
        "role": record.role,
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "revoked": record.revoked,
        "revoked_at": record.revoked_at,
        "created_at": record.created_at,
    }


def config_row(config: UserConnectorConfig) -> dict:
    return {
        "id": config.id,
        "owner_uid": config.owner_uid,
        "connector_id": config.connector_id,
        "credential_id": config.credential_id,
        "allowed_tools": list(config.allowed_tools),
        "defaults": dict(config.defaults),
        "created_at": config.created_at,
        "updated_at": config.updated_at or config.created_at,
    }


def token(pat_id: str = "p1") -> PersonalAccessToken:
    return PersonalAccessToken(
        id=pat_id,
        owner_uid="emp1",
        name="unit",
        token_hash=f"hash-{pat_id}",
        scopes=("tasks:read",),
        tenant_id="t1",
        role="employee",
        expires_at=NOW + timedelta(days=1),
        created_at=NOW,
    )


def config(config_id: str = "c1") -> UserConnectorConfig:
    return UserConnectorConfig(
        id=config_id,
        owner_uid="emp1",
        connector_id="A01",
        credential_id="cred-1",
        allowed_tools=("list_repos",),
        defaults={"ref": "main"},
        created_at=NOW,
        updated_at=NOW,
    )


async def test_pat_store_statements_and_conversions():
    record = token()
    session = FakeSession(
        FakeResult(),
        FakeResult([pat_row(record)]),
        FakeResult([pat_row(record)]),
        FakeResult([pat_row(record)]),
        FakeResult(rowcount=1),
        FakeResult(["p1"]),
        FakeResult([pat_row(record)]),
        FakeResult(["p1", "p2"]),
    )
    store = FakePatStore(session)
    await store.create(record)
    assert await store.get("p1") == record
    assert await store.get_by_hash("hash-p1") == record
    assert await store.list_by_owner("emp1") == [record]
    used = record.used(NOW + timedelta(minutes=1))
    await store.save(used)
    assert await store.revoke("p1", owner_uid="emp1", now=NOW) is not None
    assert await store.revoke_prefix("emp1", reason="offboard", now=NOW) == 2


async def test_pat_store_errors():
    record = token()
    session = FakeSession(
        IntegrityError("insert", {}, Exception("dup")),
        FakeResult(rowcount=0),
        FakeResult([]),
    )
    store = FakePatStore(session)
    with pytest.raises(Conflict):
        await store.create(record)
    with pytest.raises(NotFound):
        await store.save(record)
    assert await store.revoke("missing", owner_uid=None, now=NOW) is None


async def test_config_store_insert_update_and_queries():
    item = config()
    session = FakeSession(
        FakeResult([]),                # save: select existing -> insert
        FakeResult(),
        FakeResult([config_row(item)]),
        FakeResult([config_row(item)]),
        FakeResult([config_row(item)]),
        FakeResult([config_row(item)]),
        FakeResult([config_row(item)]),  # save: select existing -> update
        FakeResult(),
        FakeResult(),
    )
    store = FakeConfigStore(session)
    await store.save(item)
    assert await store.get("c1") == item
    assert await store.get_by_connector("emp1", "A01") == item
    assert await store.list_by_owner("emp1") == [item]
    updated = item.updated_with(
        now=NOW + timedelta(minutes=1),
        credential_id=None,
        allowed_tools=("list_repos", "get_file"),
        defaults={},
    )
    await store.save(updated)
    await store.delete("c1")


async def test_config_store_unique_conflict():
    item = config()
    session = FakeSession(
        FakeResult([]),
        IntegrityError("insert", {}, Exception("unique")),
    )
    store = FakeConfigStore(session)
    with pytest.raises(Conflict):
        await store.save(item)