"""API-layer settlement table and row conversions.

Kept in its own metadata so the domain schema's table inventory is unchanged;
deployments create it through :func:`create_settlement_schema`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    Index,
    Integer,
    Numeric,
    Text,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from tidal.distribution import SettlementRecord


class SettlementBase(DeclarativeBase):
    """Metadata root for API-layer tables."""


class SettlementRow(SettlementBase):
    __tablename__ = "settlement_records"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending','confirmed','settled','disputed')",
            name="ck_settlement_records_state",
        ),
        Index(
            "uq_settlement_records_tenant_period",
            "tenant_id",
            "period",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    period: Mapped[str] = mapped_column(Text, nullable=False)
    cpu_hours: Mapped[float] = mapped_column(Double, nullable=False)
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_count: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(Text)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


async def create_settlement_schema(engine: AsyncEngine) -> None:
    """Create the settlement table (called by the deployment composition root)."""

    async with engine.begin() as connection:
        await connection.run_sync(SettlementBase.metadata.create_all)


def aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def to_record(row: SettlementRow) -> SettlementRecord:
    return SettlementRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        period=row.period,
        cpu_hours=row.cpu_hours,
        tokens=row.tokens,
        task_count=row.task_count,
        amount=Decimal(row.amount),
        currency=row.currency,
        state=row.state,
        confirmed_by=row.confirmed_by,
        settled_at=aware(row.settled_at),
        created_at=aware(row.created_at),
        updated_at=aware(row.updated_at),
    )


def record_values(record: SettlementRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "period": record.period,
        "cpu_hours": record.cpu_hours,
        "tokens": record.tokens,
        "task_count": record.task_count,
        "amount": record.amount,
        "currency": record.currency,
        "state": record.state,
        "confirmed_by": record.confirmed_by,
        "settled_at": record.settled_at,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def assign_row(row: SettlementRow, record: SettlementRecord) -> None:
    for name, value in record_values(record).items():
        setattr(row, name, value)