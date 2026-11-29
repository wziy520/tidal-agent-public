"""Periodic subscription storage (in-memory and PostgreSQL).

A subscription is a durable ``workflow_id + cron + params + owner`` record.
The scheduler service claims due rows with a compare-and-swap update before
submitting a task, so two API replicas never double-fire the same slot.

Schema ownership: Alembic revision ``0015_subscriptions`` creates the table
and its indexes, so a migrated deployment never relies on lazy DDL.  The
adapter keeps an idempotent ``ensure_schema`` bootstrap (same statements) for
isolated test databases and single-process local runs; production paths run
against the migrated schema.  The table deliberately references neither
``tasks`` nor ``tenants`` so the migration has no ordering constraints.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase

SUBSCRIPTION_DDL = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    title TEXT NOT NULL,
    task_type TEXT NOT NULL,
    cron TEXT NOT NULL,
    timezone TEXT NOT NULL,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    next_run_at TIMESTAMPTZ,
    last_run_at TIMESTAMPTZ,
    last_task_id TEXT,
    last_error TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
)
"""
SUBSCRIPTION_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_subscriptions_due "
    "ON subscriptions (next_run_at) WHERE enabled"
)
SUBSCRIPTION_OWNER_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_subscriptions_owner "
    "ON subscriptions (tenant_id, owner_uid)"
)

_METADATA = sa.MetaData()
SUBSCRIPTIONS = sa.Table(
    "subscriptions",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("tenant_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("workflow_id", sa.Text(), nullable=False),
    sa.Column("title", sa.Text(), nullable=False),
    sa.Column("task_type", sa.Text(), nullable=False),
    sa.Column("cron", sa.Text(), nullable=False),
    sa.Column("timezone", sa.Text(), nullable=False),
    sa.Column("params", JSONB(), nullable=False),
    sa.Column("enabled", sa.Boolean(), nullable=False),
    sa.Column("next_run_at", sa.DateTime(timezone=True)),
    sa.Column("last_run_at", sa.DateTime(timezone=True)),
    sa.Column("last_task_id", sa.Text()),
    sa.Column("last_error", sa.Text()),
    sa.Column("run_count", sa.Integer(), nullable=False),
    sa.Column("failure_count", sa.Integer(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


@dataclass(frozen=True)
class SubscriptionRecord:
    id: str
    tenant_id: str
    owner_uid: str
    workflow_id: str
    title: str
    task_type: str
    cron: str
    timezone: str
    params: Mapping[str, Any]
    enabled: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_task_id: str | None
    last_error: str | None
    run_count: int
    failure_count: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.params, Mapping):
            raise TypeError("subscription params must be a mapping")
        object.__setattr__(self, "params", copy.deepcopy(dict(self.params)))

    def with_changes(self, **changes: Any) -> SubscriptionRecord:
        """Return an immutable copy; ``params`` is always deep-copied."""

        changes["params"] = copy.deepcopy(
            dict(changes.get("params", self.params))
        )
        return replace(self, **changes)


class SubscriptionStore(Protocol):
    async def get(self, subscription_id: str) -> SubscriptionRecord | None: ...

    async def list_for_owner(
        self, tenant_id: str, owner_uid: str
    ) -> list[SubscriptionRecord]: ...

    async def list_all(self) -> list[SubscriptionRecord]: ...

    async def list_due(
        self, now: datetime, limit: int = 100
    ) -> list[SubscriptionRecord]: ...

    async def save(self, record: SubscriptionRecord) -> None: ...

    async def delete(self, subscription_id: str) -> bool: ...

    async def claim(
        self,
        subscription_id: str,
        *,
        expected_next_run_at: datetime | None,
        now: datetime,
        next_run_at: datetime,
    ) -> SubscriptionRecord | None: ...


class MemorySubscriptionStore:
    """Process-local store for unit tests and single-replica development."""

    def __init__(self) -> None:
        self._items: dict[str, SubscriptionRecord] = {}
        self._lock = asyncio.Lock()

    async def get(self, subscription_id: str) -> SubscriptionRecord | None:
        async with self._lock:
            return self._copy(self._items.get(subscription_id))

    async def list_for_owner(
        self, tenant_id: str, owner_uid: str
    ) -> list[SubscriptionRecord]:
        async with self._lock:
            rows = [
                record
                for record in self._items.values()
                if record.tenant_id == tenant_id and record.owner_uid == owner_uid
            ]
        return sorted((self._copy(row) for row in rows), key=lambda row: row.created_at)

    async def list_all(self) -> list[SubscriptionRecord]:
        async with self._lock:
            rows = list(self._items.values())
        return sorted((self._copy(row) for row in rows), key=lambda row: row.created_at)

    async def list_due(
        self, now: datetime, limit: int = 100
    ) -> list[SubscriptionRecord]:
        async with self._lock:
            rows = [
                record
                for record in self._items.values()
                if record.enabled
                and record.next_run_at is not None
                and record.next_run_at <= now
            ]
        ordered = sorted(rows, key=lambda row: (row.next_run_at, row.id))[:limit]
        return [self._copy(row) for row in ordered]

    async def save(self, record: SubscriptionRecord) -> None:
        async with self._lock:
            self._items[record.id] = self._copy(record)

    async def delete(self, subscription_id: str) -> bool:
        async with self._lock:
            return self._items.pop(subscription_id, None) is not None

    async def claim(
        self,
        subscription_id: str,
        *,
        expected_next_run_at: datetime | None,
        now: datetime,
        next_run_at: datetime,
    ) -> SubscriptionRecord | None:
        async with self._lock:
            record = self._items.get(subscription_id)
            if (
                record is None
                or not record.enabled
                or record.next_run_at != expected_next_run_at
            ):
                return None
            claimed = record.with_changes(
                next_run_at=next_run_at,
                last_run_at=now,
                updated_at=now,
                run_count=record.run_count + 1,
            )
            self._items[subscription_id] = claimed
            return self._copy(claimed)

    @staticmethod
    def _copy(record: SubscriptionRecord | None) -> SubscriptionRecord | None:
        if record is None:
            return None
        return record.with_changes(params=copy.deepcopy(dict(record.params)))


def _values(record: SubscriptionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "owner_uid": record.owner_uid,
        "workflow_id": record.workflow_id,
        "title": record.title,
        "task_type": record.task_type,
        "cron": record.cron,
        "timezone": record.timezone,
        "params": copy.deepcopy(dict(record.params)),
        "enabled": record.enabled,
        "next_run_at": record.next_run_at,
        "last_run_at": record.last_run_at,
        "last_task_id": record.last_task_id,
        "last_error": record.last_error,
        "run_count": record.run_count,
        "failure_count": record.failure_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _record(row: Mapping[str, Any]) -> SubscriptionRecord:
    return SubscriptionRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        owner_uid=row["owner_uid"],
        workflow_id=row["workflow_id"],
        title=row["title"],
        task_type=row["task_type"],
        cron=row["cron"],
        timezone=row["timezone"],
        params=dict(row["params"] or {}),
        enabled=bool(row["enabled"]),
        next_run_at=row["next_run_at"],
        last_run_at=row["last_run_at"],
        last_task_id=row["last_task_id"],
        last_error=row["last_error"],
        run_count=int(row["run_count"]),
        failure_count=int(row["failure_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PgSubscriptionStore(PgRepoBase):
    def __init__(self, session_factory) -> None:  # noqa: ANN001
        super().__init__(session_factory)
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._schema_lock:
            if self._schema_ready:
                return
            async with self._session_factory() as session, session.begin():
                await session.execute(sa.text(SUBSCRIPTION_DDL))
                await session.execute(sa.text(SUBSCRIPTION_INDEX_DDL))
                await session.execute(sa.text(SUBSCRIPTION_OWNER_INDEX_DDL))
            self._schema_ready = True

    async def get(
        self, subscription_id: str, *, session: AsyncSession | None = None
    ) -> SubscriptionRecord | None:
        await self.ensure_schema()
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(SUBSCRIPTIONS).where(
                        SUBSCRIPTIONS.c.id == subscription_id
                    )
                )
            ).mappings().first()
            return None if row is None else _record(dict(row))

    async def list_for_owner(
        self,
        tenant_id: str,
        owner_uid: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[SubscriptionRecord]:
        await self.ensure_schema()
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(SUBSCRIPTIONS)
                    .where(
                        SUBSCRIPTIONS.c.tenant_id == tenant_id,
                        SUBSCRIPTIONS.c.owner_uid == owner_uid,
                    )
                    .order_by(SUBSCRIPTIONS.c.created_at, SUBSCRIPTIONS.c.id)
                )
            ).mappings().all()
            return [_record(dict(row)) for row in rows]

    async def list_all(
        self, *, session: AsyncSession | None = None
    ) -> list[SubscriptionRecord]:
        await self.ensure_schema()
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(SUBSCRIPTIONS).order_by(
                        SUBSCRIPTIONS.c.created_at, SUBSCRIPTIONS.c.id
                    )
                )
            ).mappings().all()
            return [_record(dict(row)) for row in rows]

    async def list_due(
        self,
        now: datetime,
        limit: int = 100,
        *,
        session: AsyncSession | None = None,
    ) -> list[SubscriptionRecord]:
        await self.ensure_schema()
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(SUBSCRIPTIONS)
                    .where(
                        SUBSCRIPTIONS.c.enabled.is_(True),
                        SUBSCRIPTIONS.c.next_run_at.is_not(None),
                        SUBSCRIPTIONS.c.next_run_at <= now,
                    )
                    .order_by(SUBSCRIPTIONS.c.next_run_at, SUBSCRIPTIONS.c.id)
                    .limit(limit)
                )
            ).mappings().all()
            return [_record(dict(row)) for row in rows]

    async def save(
        self, record: SubscriptionRecord, *, session: AsyncSession | None = None
    ) -> None:
        await self.ensure_schema()
        values = _values(record)
        statement = pg_insert(SUBSCRIPTIONS).values(**values)
        upsert = statement.on_conflict_do_update(
            index_elements=[SUBSCRIPTIONS.c.id],
            set_={
                name: getattr(statement.excluded, name)
                for name in values
                if name != "id"
            },
        )
        async with self._scope(session) as current:
            await current.execute(upsert)

    async def delete(
        self, subscription_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        await self.ensure_schema()
        async with self._scope(session) as current:
            result = await current.execute(
                sa.delete(SUBSCRIPTIONS).where(SUBSCRIPTIONS.c.id == subscription_id)
            )
            return bool(result.rowcount)

    async def claim(
        self,
        subscription_id: str,
        *,
        expected_next_run_at: datetime | None,
        now: datetime,
        next_run_at: datetime,
        session: AsyncSession | None = None,
    ) -> SubscriptionRecord | None:
        await self.ensure_schema()
        statement = (
            sa.update(SUBSCRIPTIONS)
            .where(
                SUBSCRIPTIONS.c.id == subscription_id,
                SUBSCRIPTIONS.c.enabled.is_(True),
                SUBSCRIPTIONS.c.next_run_at == expected_next_run_at,
            )
            .values(
                next_run_at=next_run_at,
                last_run_at=now,
                updated_at=now,
                run_count=SUBSCRIPTIONS.c.run_count + 1,
            )
            .returning(SUBSCRIPTIONS)
        )
        async with self._scope(session) as current:
            row = (await current.execute(statement)).mappings().first()
            return None if row is None else _record(dict(row))


__all__ = [
    "MemorySubscriptionStore",
    "PgSubscriptionStore",
    "SUBSCRIPTION_DDL",
    "SUBSCRIPTION_INDEX_DDL",
    "SubscriptionRecord",
    "SubscriptionStore",
]