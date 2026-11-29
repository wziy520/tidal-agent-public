"""PostgreSQL stores for API-layer records (distributions, notification prefs).

The API server previously kept these in memory even in production.  Both tables
already exist in the initial migration (``distribution_records`` and
``notification_preferences``), so no schema change is introduced here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters.pg_base import PgRepoBase
from tidal.distribution import DistributionRecord, NotificationPreference

_METADATA = sa.MetaData()

DISTRIBUTION = sa.Table(
    "distribution_records",
    _METADATA,
    sa.Column("id", sa.Text(), primary_key=True),
    sa.Column("task_id", sa.Text(), nullable=False),
    sa.Column("owner_uid", sa.Text(), nullable=False),
    sa.Column("kind", sa.Text(), nullable=False),
    sa.Column("target", JSONB(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("attempts", sa.SmallInteger(), nullable=False),
    sa.Column("result_ref", sa.Text()),
    sa.Column("error", sa.Text()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

NOTIFICATION_PREFERENCE = sa.Table(
    "notification_preferences",
    _METADATA,
    sa.Column("uid", sa.Text(), primary_key=True),
    sa.Column("channels", ARRAY(sa.Text()), nullable=False),
    sa.Column("events", ARRAY(sa.Text()), nullable=False),
    sa.Column("im_webhook", sa.Text()),
    sa.Column("email", sa.Text()),
)


def _record(row: Mapping[str, Any]) -> DistributionRecord:
    return DistributionRecord(
        id=row["id"],
        task_id=row["task_id"],
        owner_uid=row["owner_uid"],
        target=row["target"],
        state=row["state"],
        attempts=row["attempts"],
        result_ref=row["result_ref"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _values(record: DistributionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "task_id": record.task_id,
        "owner_uid": record.owner_uid,
        "kind": record.target.kind,
        "target": record.target.model_dump(mode="json"),
        "state": record.state,
        "attempts": record.attempts,
        "result_ref": record.result_ref,
        "error": record.error,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


class PgDistributionRepo(PgRepoBase):
    async def get(
        self, record_id: str, *, session: AsyncSession | None = None
    ) -> DistributionRecord | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(DISTRIBUTION).where(DISTRIBUTION.c.id == record_id)
                )
            ).mappings().first()
            return None if row is None else _record(dict(row))

    async def list_for_task(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> list[DistributionRecord]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(
                    sa.select(DISTRIBUTION)
                    .where(DISTRIBUTION.c.task_id == task_id)
                    .order_by(DISTRIBUTION.c.created_at, DISTRIBUTION.c.id)
                )
            ).mappings().all()
            return [_record(dict(row)) for row in rows]

    async def save(
        self, record: DistributionRecord, *, session: AsyncSession | None = None
    ) -> None:
        values = _values(record)
        insert = pg_insert(DISTRIBUTION).values(**values)
        statement = insert.on_conflict_do_update(
            index_elements=[DISTRIBUTION.c.id],
            set_={
                name: getattr(insert.excluded, name)
                for name in values
                if name != "id"
            },
        )
        async with self._scope(session) as current:
            await current.execute(statement)


class PgNotificationPreferenceRepo(PgRepoBase):
    async def get(
        self, uid: str, *, session: AsyncSession | None = None
    ) -> NotificationPreference | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    sa.select(NOTIFICATION_PREFERENCE).where(
                        NOTIFICATION_PREFERENCE.c.uid == uid
                    )
                )
            ).mappings().first()
            if row is None:
                return None
            return NotificationPreference(
                uid=row["uid"],
                channels=list(row["channels"] or []),
                events=list(row["events"] or []),
                im_webhook=row["im_webhook"],
                email=row["email"],
            )

    async def save(
        self,
        preference: NotificationPreference,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        values = {
            "uid": preference.uid,
            "channels": list(preference.channels),
            "events": list(preference.events),
            "im_webhook": preference.im_webhook,
            "email": preference.email,
        }
        insert = pg_insert(NOTIFICATION_PREFERENCE).values(**values)
        statement = insert.on_conflict_do_update(
            index_elements=[NOTIFICATION_PREFERENCE.c.uid],
            set_={
                name: getattr(insert.excluded, name)
                for name in values
                if name != "uid"
            },
        )
        async with self._scope(session) as current:
            await current.execute(statement)


__all__ = ["PgDistributionRepo", "PgNotificationPreferenceRepo"]