"""PG repositories for tenants, audit, usage and events."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from tidal.adapters._const import AGGREGATE_TASK_ID
from tidal.adapters.pg_base import PgRepoBase
from tidal.adapters.pg_convert import (
    audit_from_mapping,
    audit_to_values,
    tenant_from_mapping,
    tenant_to_values,
    validate_page,
)
from tidal.adapters.pg_schema import (
    AuditLogRow,
    TaskEventRow,
    TenantRow,
    UsageRecordRow,
)
from tidal.adapters.pg_sql import AUDIT_LOCK_SQL
from tidal.audit import entry_with_hash, verify_chain
from tidal.errors import Conflict, UpstreamError
from tidal.models import GENESIS_HASH, AuditEntry, TaskEvent, Tenant, UsageRecord


def _as_utc(ts: datetime) -> datetime:
    """Normalize an instant to UTC.

    ``timestamptz`` round-trips as UTC regardless of the input timezone, so the
    audit hash (which includes ``ts.isoformat()``) must be computed over a
    UTC-normalized timestamp.  Otherwise a chain appended with e.g. ``+08:00``
    timestamps fails verification after a database round-trip.
    """

    return ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def _tenant_values(row: TenantRow) -> dict[str, Any]:
    return {
        column.name: getattr(row, column.name) for column in TenantRow.__table__.columns
    }


class PgTenantRepo(PgRepoBase):
    async def get(
        self, tenant_id: str, *, session: AsyncSession | None = None
    ) -> Tenant | None:
        async with self._scope(session) as s:
            row = await s.get(TenantRow, tenant_id)
            return None if row is None else tenant_from_mapping(_tenant_values(row))

    async def save(
        self, tenant: Tenant, *, session: AsyncSession | None = None
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        values = tenant_to_values(tenant)
        insert_stmt = pg_insert(TenantRow).values(**values)
        update_columns = {
            name: getattr(insert_stmt.excluded, name)
            for name in values
            if name != "id"
        }
        try:
            async with self._scope(session) as s:
                await s.execute(
                    insert_stmt.on_conflict_do_update(
                        index_elements=[TenantRow.id], set_=update_columns
                    )
                )
        except IntegrityError as exc:
            raise Conflict(
                f"tenant {tenant.id} violates a constraint (kind/namespace)"
            ) from exc

    async def list(
        self, page: int, limit: int, *, session: AsyncSession | None = None
    ) -> tuple[list[Tenant], int]:
        validate_page(page, limit)
        async with self._scope(session) as s:
            total = int(
                await s.scalar(select(func.count()).select_from(TenantRow)) or 0
            )
            rows = (
                await s.execute(
                    select(TenantRow)
                    .order_by(TenantRow.created_at.desc(), TenantRow.id.asc())
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            ).scalars().all()
            return [tenant_from_mapping(_tenant_values(row)) for row in rows], total

    async def by_owner(
        self, owner_uid: str, *, session: AsyncSession | None = None
    ) -> list[Tenant]:
        async with self._scope(session) as s:
            rows = (
                await s.execute(
                    select(TenantRow)
                    .where(TenantRow.owner_uid == owner_uid)
                    .order_by(TenantRow.id.asc())
                )
            ).scalars().all()
            return [tenant_from_mapping(_tenant_values(row)) for row in rows]


class PgAuditRepo(PgRepoBase):
    async def append(
        self, entry: AuditEntry, *, session: AsyncSession | None = None
    ) -> str:
        try:
            async with self._scope(session) as s:
                await s.execute(AUDIT_LOCK_SQL)
                last_hash = await s.scalar(
                    select(AuditLogRow.hash).order_by(AuditLogRow.id.desc()).limit(1)
                )
                prev_hash = last_hash or GENESIS_HASH
                if entry.prev_hash and entry.prev_hash != prev_hash:
                    raise Conflict("audit prev_hash does not match chain head")
                prepared = entry_with_hash(
                    entry.model_copy(update={"ts": _as_utc(entry.ts)}), prev_hash
                )
                s.add(AuditLogRow(**audit_to_values(prepared)))
                await s.flush()
                return prepared.hash
        except IntegrityError as exc:
            raise Conflict(f"audit entry already exists: {entry.entry_id}") from exc

    async def query(
        self,
        tenant_id: str | None,
        page: int,
        limit: int,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[list[AuditEntry], int]:
        validate_page(page, limit)
        conditions = []
        if tenant_id is not None:
            conditions.append(AuditLogRow.tenant_id == tenant_id)
        async with self._scope(session) as s:
            total = int(
                await s.scalar(
                    select(func.count()).select_from(AuditLogRow).where(*conditions)
                )
                or 0
            )
            rows = (
                await s.execute(
                    select(AuditLogRow)
                    .where(*conditions)
                    .order_by(AuditLogRow.ts.desc(), AuditLogRow.id.desc())
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            ).scalars().all()
            return [audit_from_mapping(row.__dict__) for row in rows], total

    async def verify_chain(self, *, session: AsyncSession | None = None) -> bool:
        async with self._scope(session) as s:
            rows = (
                await s.execute(select(AuditLogRow).order_by(AuditLogRow.id.asc()))
            ).scalars().all()
        return verify_chain([audit_from_mapping(row.__dict__) for row in rows])


class PgUsageRepo(PgRepoBase):
    async def record(
        self, record: UsageRecord, *, session: AsyncSession | None = None
    ) -> None:
        async with self._scope(session) as s:
            s.add(
                UsageRecordRow(
                    tenant_id=record.tenant_id,
                    task_id=record.task_id,
                    ts=record.ts,
                    tokens=record.tokens,
                    tokens_in=record.attributed_tokens_in,
                    tokens_out=record.attributed_tokens_out,
                    cpu_seconds=record.cpu_seconds,
                )
            )
            await s.flush()

    async def daily_totals(
        self, tenant_id: str, day: date, *, session: AsyncSession | None = None
    ) -> UsageRecord:
        start = datetime.combine(day, time.min, tzinfo=UTC)
        end = start + timedelta(days=1)
        async with self._scope(session) as s:
            row = (
                await s.execute(
                    select(
                        func.coalesce(func.sum(UsageRecordRow.tokens), 0),
                        func.coalesce(
                            func.sum(
                                case(
                                    (
                                        UsageRecordRow.tokens_in
                                        + UsageRecordRow.tokens_out
                                        == 0,
                                        UsageRecordRow.tokens,
                                    ),
                                    else_=UsageRecordRow.tokens_in,
                                )
                            ),
                            0,
                        ),
                        func.coalesce(func.sum(UsageRecordRow.tokens_out), 0),
                        func.coalesce(func.sum(UsageRecordRow.cpu_seconds), 0.0),
                    ).where(
                        UsageRecordRow.tenant_id == tenant_id,
                        UsageRecordRow.ts >= start,
                        UsageRecordRow.ts < end,
                    )
                )
            ).one()
        return UsageRecord(
            tenant_id=tenant_id,
            task_id=AGGREGATE_TASK_ID,
            ts=start,
            tokens=int(row[0] or 0),
            tokens_in=int(row[1] or 0),
            tokens_out=int(row[2] or 0),
            cpu_seconds=float(row[3] or 0.0),
        )


class PgEventSink(PgRepoBase):
    async def publish(
        self, event: TaskEvent, *, session: AsyncSession | None = None
    ) -> None:
        try:
            async with self._scope(session) as s:
                s.add(
                    TaskEventRow(
                        task_id=event.task_id,
                        from_state=event.from_state.value,
                        to_state=event.to_state.value,
                        ts=event.ts,
                        reason=event.reason,
                        actor=event.actor,
                    )
                )
                await s.flush()
        except SQLAlchemyError as exc:
            raise UpstreamError(f"failed to publish task event: {exc}") from exc