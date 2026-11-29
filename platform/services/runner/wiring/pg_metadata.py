"""PostgreSQL adapter for the runner's per-attempt metadata.

Implements the same :class:`services.runner.repositories.RunMetadataRepo`
protocol as the in-memory adapter, with ``updated_at`` optimistic locking.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from services.runner.models import RunMetadata
from services.wiring.pg_convert import (
    run_metadata_from_mapping,
    run_metadata_to_values,
)
from services.wiring.pg_models import RunMetadataRow
from tidal.adapters.pg_base import PgRepoBase
from tidal.errors import Conflict

__all__ = ["PgRunMetadataRepo"]


def _row_values(row: RunMetadataRow) -> dict[str, Any]:
    return {
        column.name: getattr(row, column.name)
        for column in RunMetadataRow.__table__.columns
    }


class PgRunMetadataRepo(PgRepoBase):
    async def get(
        self, task_id: str, *, session: AsyncSession | None = None
    ) -> RunMetadata | None:
        async with self._scope(session) as current:
            row = await current.get(RunMetadataRow, task_id)
            return None if row is None else run_metadata_from_mapping(_row_values(row))

    async def save(
        self, meta: RunMetadata, *, session: AsyncSession | None = None
    ) -> None:
        values = run_metadata_to_values(meta)
        statement = pg_insert(RunMetadataRow).values(**values)
        excluded = statement.excluded
        update_columns = {
            name: getattr(excluded, name)
            for name in values
            if name != "task_id"
        }
        upsert = statement.on_conflict_do_update(
            index_elements=[RunMetadataRow.task_id],
            set_=update_columns,
            where=RunMetadataRow.updated_at <= excluded.updated_at,
        ).returning(RunMetadataRow.task_id)
        async with self._scope(session) as current:
            row = (await current.execute(upsert)).first()
            if row is None:
                raise Conflict(
                    f"stale run metadata for {meta.task_id}: updated_at moved backwards"
                )

    async def by_job_name(
        self, job_name: str, *, session: AsyncSession | None = None
    ) -> RunMetadata | None:
        async with self._scope(session) as current:
            row = (
                await current.execute(
                    select(RunMetadataRow)
                    .where(RunMetadataRow.job_name == job_name)
                    .order_by(RunMetadataRow.updated_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            return None if row is None else run_metadata_from_mapping(_row_values(row))

    async def list_all(
        self, *, session: AsyncSession | None = None
    ) -> list[RunMetadata]:
        async with self._scope(session) as current:
            rows = (
                await current.execute(select(RunMetadataRow))
            ).scalars().all()
            return [run_metadata_from_mapping(_row_values(row)) for row in rows]

    async def mark_drain(
        self,
        task_id: str,
        reason: str,
        deadline_at: datetime,
        now: datetime,
        *,
        session: AsyncSession | None = None,
    ) -> RunMetadata | None:
        meta = await self.get(task_id, session=session)
        if meta is None:
            return None
        updated = meta.with_drain(reason, deadline_at, now)
        await self.save(updated, session=session)
        return updated

    async def record_heartbeat(
        self,
        task_id: str,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
        session: AsyncSession | None = None,
    ) -> RunMetadata | None:
        meta = await self.get(task_id, session=session)
        if meta is None:
            return None
        updated = meta.with_heartbeat(
            ts,
            step,
            tokens,
            cpu_seconds,
            now,
            checkpoint_step=checkpoint_step,
            checkpoint_uri=checkpoint_uri,
        )
        await self.save(updated, session=session)
        return updated