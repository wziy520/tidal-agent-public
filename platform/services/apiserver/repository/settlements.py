"""Settlement persistence and period aggregation (D-016).

The in-memory store aggregates the public ``UsageRepo.daily_totals`` port so it
works with every usage adapter; the PostgreSQL store aggregates the usage table
in one query.  Pricing is injected from settings -- no magic numbers live here.
"""

from __future__ import annotations

import asyncio
import calendar
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol, runtime_checkable

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from services.apiserver.repository.settlement_models import (
    SettlementRow,
    assign_row,
    record_values,
    to_record,
)
from tidal.adapters.pg_base import PgRepoBase
from tidal.adapters.pg_schema import UsageRecordRow
from tidal.distribution import SettlementRecord, validate_settlement_transition
from tidal.errors import NotFound, ValidationError
from tidal.models import Task
from tidal.ports import TaskRepo, UsageRepo

PERIOD_PATTERN = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
PAGE_SIZE = 200
MAX_PAGES = 1000


@dataclass(frozen=True)
class SettlementPricing:
    cpu_hour: Decimal
    per_1k_tokens: Decimal
    per_1k_completion_tokens: Decimal | None = None
    currency: str = "CNY"

    def amount(
        self,
        cpu_hours: float,
        tokens: int,
        *,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
    ) -> Decimal:
        cpu_part = Decimal(str(cpu_hours)) * self.cpu_hour
        if tokens_in is None and tokens_out is None:
            token_part = Decimal(tokens) / Decimal(1000) * self.per_1k_tokens
        else:
            input_tokens = tokens if tokens_in is None else tokens_in
            output_tokens = 0 if tokens_out is None else tokens_out
            completion_price = (
                self.per_1k_tokens
                if self.per_1k_completion_tokens is None
                else self.per_1k_completion_tokens
            )
            token_part = (
                Decimal(input_tokens) / Decimal(1000) * self.per_1k_tokens
                + Decimal(output_tokens) / Decimal(1000) * completion_price
            )
        return (cpu_part + token_part).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )


@runtime_checkable
class SettlementStore(Protocol):
    async def generate(self, tenant_id: str, period: str) -> SettlementRecord: ...

    async def transition(
        self, record_id: str, to_state: str, actor: str
    ) -> SettlementRecord: ...

    async def get(self, record_id: str) -> SettlementRecord | None: ...

    async def list(
        self, tenant_id: str | None, period: str | None
    ) -> list[SettlementRecord]: ...


def period_bounds(period: str) -> tuple[datetime, datetime]:
    match = PERIOD_PATTERN.fullmatch(period)
    if match is None:
        raise ValidationError("period must be formatted as YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    start = datetime(year, month, 1, tzinfo=UTC)
    last_day = calendar.monthrange(year, month)[1]
    end = datetime(year, month, last_day, 23, 59, 59, 999999, tzinfo=UTC)
    return start, end


def next_period_start(start: datetime) -> datetime:
    return (
        datetime(start.year + 1, 1, 1, tzinfo=UTC)
        if start.month == 12
        else datetime(start.year, start.month + 1, 1, tzinfo=UTC)
    )


def _validate_transition(current: str, target: str) -> None:
    validate_settlement_transition(current, target)


def _applied(
    record: SettlementRecord, target: str, actor: str, now: datetime
) -> SettlementRecord:
    return record.transition(target, now, actor=actor)


class MemorySettlementRepo:
    """In-memory settlement store with per-tenant period aggregation."""

    def __init__(
        self,
        usage: UsageRepo,
        tasks: TaskRepo | None = None,
        *,
        clock: Callable[[], datetime],
        pricing: SettlementPricing,
    ) -> None:
        self._usage = usage
        self._tasks = tasks
        self._clock = clock
        self._pricing = pricing
        self._lock = asyncio.Lock()
        self._records: dict[str, SettlementRecord] = {}

    async def generate(self, tenant_id: str, period: str) -> SettlementRecord:
        start, _end = period_bounds(period)
        async with self._lock:
            existing = self._find(tenant_id, period)
            if existing is not None:
                return existing
            cpu_seconds, tokens, tokens_in, tokens_out = await self._usage_totals(
                tenant_id, start, period
            )
            task_count = await self._task_count(tenant_id, start, period)
            record = self._build(
                tenant_id,
                period,
                cpu_seconds,
                tokens,
                task_count,
                tokens_in,
                tokens_out,
            )
            self._records[record.id] = record
            return record

    async def transition(
        self, record_id: str, to_state: str, actor: str
    ) -> SettlementRecord:
        async with self._lock:
            record = self._records.get(record_id)
            if record is None:
                raise NotFound("settlement not found")
            _validate_transition(record.state, to_state)
            updated = _applied(record, to_state, actor, self._clock())
            self._records[record_id] = updated
            return updated

    async def get(self, record_id: str) -> SettlementRecord | None:
        async with self._lock:
            return self._records.get(record_id)

    async def list(
        self, tenant_id: str | None, period: str | None
    ) -> list[SettlementRecord]:
        async with self._lock:
            rows = [
                record
                for record in self._records.values()
                if (tenant_id is None or record.tenant_id == tenant_id)
                and (period is None or record.period == period)
            ]
        rows.sort(key=lambda row: (-row.created_at.timestamp(), row.id))
        return rows

    def _find(self, tenant_id: str, period: str) -> SettlementRecord | None:
        for record in self._records.values():
            if record.tenant_id == tenant_id and record.period == period:
                return record
        return None

    async def _usage_totals(
        self, tenant_id: str, start: datetime, period: str
    ) -> tuple[float, int, int, int]:
        cpu_seconds = 0.0
        tokens = 0
        tokens_in = 0
        tokens_out = 0
        day = start.date()
        stop = next_period_start(start).date()
        while day < stop:
            aggregate = await self._usage.daily_totals(tenant_id, day)
            cpu_seconds += float(aggregate.cpu_seconds)
            tokens += int(aggregate.tokens)
            tokens_in += int(aggregate.tokens_in)
            tokens_out += int(aggregate.tokens_out)
            day = date.fromordinal(day.toordinal() + 1)
        return cpu_seconds, tokens, tokens_in, tokens_out

    async def _task_count(self, tenant_id: str, start: datetime, period: str) -> int:
        if self._tasks is None:
            return 0
        _start, end = period_bounds(period)
        count = 0
        page = 1
        while page <= MAX_PAGES:
            rows, total = await self._tasks.list(tenant_id, None, page, PAGE_SIZE)
            count += sum(1 for task in rows if _within(task, start, end))
            if page * PAGE_SIZE >= total or not rows:
                break
            page += 1
        return count

    def _build(
        self,
        tenant_id: str,
        period: str,
        cpu_seconds: float,
        tokens: int,
        task_count: int,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> SettlementRecord:
        now = self._clock()
        cpu_hours = cpu_seconds / 3600.0
        return SettlementRecord(
            id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            period=period,
            cpu_hours=cpu_hours,
            tokens=tokens,
            task_count=task_count,
            amount=self._pricing.amount(
                cpu_hours, tokens, tokens_in=tokens_in, tokens_out=tokens_out
            ),
            currency=self._pricing.currency,
            state="pending",
            confirmed_by=None,
            settled_at=None,
            created_at=now,
            updated_at=now,
        )


def _within(task: Task, start: datetime, end: datetime) -> bool:
    moment = task.finished_at or task.created_at
    return start <= moment <= end


class PgSettlementRepo(PgRepoBase):
    """PostgreSQL settlement store; period usage is aggregated in one query."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime],
        pricing: SettlementPricing,
    ) -> None:
        super().__init__(session_factory)
        self._clock = clock
        self._pricing = pricing

    async def generate(self, tenant_id: str, period: str) -> SettlementRecord:
        start, end = period_bounds(period)
        try:
            return await self._generate_once(tenant_id, period, start, end)
        except IntegrityError:
            # A concurrent request created the same (tenant, period) row.
            async with self._scope(None) as session:
                existing = await self._existing(session, tenant_id, period)
            if existing is not None:
                return existing
            raise

    async def _generate_once(
        self, tenant_id: str, period: str, start: datetime, end: datetime
    ) -> SettlementRecord:
        async with self._scope(None) as session:
            existing = await self._existing(session, tenant_id, period)
            if existing is not None:
                return existing
            totals = await self._totals(session, tenant_id, start, end)
            record = self._build(tenant_id, period, *totals)
            session.add(SettlementRow(**record_values(record)))
            await session.flush()
            return record

    async def transition(
        self, record_id: str, to_state: str, actor: str
    ) -> SettlementRecord:
        async with self._scope(None) as session:
            row = await session.scalar(
                select(SettlementRow)
                .where(SettlementRow.id == record_id)
                .with_for_update()
            )
            if row is None:
                raise NotFound("settlement not found")
            current = to_record(row)
            _validate_transition(current.state, to_state)
            updated = _applied(current, to_state, actor, self._clock())
            assign_row(row, updated)
            await session.flush()
            return updated

    async def get(self, record_id: str) -> SettlementRecord | None:
        async with self._scope(None) as session:
            row = await session.get(SettlementRow, record_id)
            return None if row is None else to_record(row)

    async def list(
        self, tenant_id: str | None, period: str | None
    ) -> list[SettlementRecord]:
        conditions = []
        if tenant_id is not None:
            conditions.append(SettlementRow.tenant_id == tenant_id)
        if period is not None:
            conditions.append(SettlementRow.period == period)
        async with self._scope(None) as session:
            rows = (
                await session.execute(
                    select(SettlementRow)
                    .where(*conditions)
                    .order_by(SettlementRow.created_at.desc(), SettlementRow.id.asc())
                )
            ).scalars().all()
        return [to_record(row) for row in rows]

    async def _existing(
        self, session: AsyncSession, tenant_id: str, period: str
    ) -> SettlementRecord | None:
        row = await session.scalar(
            select(SettlementRow).where(
                SettlementRow.tenant_id == tenant_id,
                SettlementRow.period == period,
            )
        )
        return None if row is None else to_record(row)

    async def _totals(
        self, session: AsyncSession, tenant_id: str, start: datetime, end: datetime
    ) -> tuple[float, int, int, int, int]:
        legacy_in = case(
            (
                UsageRecordRow.tokens_in + UsageRecordRow.tokens_out == 0,
                UsageRecordRow.tokens,
            ),
            else_=UsageRecordRow.tokens_in,
        )
        row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(UsageRecordRow.cpu_seconds), 0.0),
                    func.coalesce(func.sum(UsageRecordRow.tokens), 0),
                    func.coalesce(func.sum(legacy_in), 0),
                    func.coalesce(func.sum(UsageRecordRow.tokens_out), 0),
                    func.count(func.distinct(UsageRecordRow.task_id)),
                ).where(
                    UsageRecordRow.tenant_id == tenant_id,
                    UsageRecordRow.ts >= start,
                    UsageRecordRow.ts <= end,
                )
            )
        ).one()
        return (
            float(row[0] or 0.0),
            int(row[1] or 0),
            int(row[4] or 0),  # task_count
            int(row[2] or 0),  # tokens_in
            int(row[3] or 0),  # tokens_out
        )

    def _build(
        self,
        tenant_id: str,
        period: str,
        cpu_seconds: float,
        tokens: int,
        task_count: int,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> SettlementRecord:
        now = self._clock()
        cpu_hours = cpu_seconds / 3600.0
        return SettlementRecord(
            id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            period=period,
            cpu_hours=cpu_hours,
            tokens=tokens,
            task_count=task_count,
            amount=self._pricing.amount(
                cpu_hours, tokens, tokens_in=tokens_in, tokens_out=tokens_out
            ),
            currency=self._pricing.currency,
            state="pending",
            confirmed_by=None,
            settled_at=None,
            created_at=now,
            updated_at=now,
        )
