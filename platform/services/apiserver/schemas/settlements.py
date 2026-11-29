"""Settlement request/response schemas (D-016)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from tidal.distribution import SettlementRecord

SettlementState = Literal["pending", "confirmed", "settled", "disputed"]
SettlementAction = Literal["confirm", "settle", "dispute"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SettlementGenerateRequest(_Strict):
    """Omit ``tenant_id`` to generate the period for every tenant."""

    tenant_id: str | None = Field(default=None, min_length=1, max_length=64)
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class SettlementEventRead(_Strict):
    id: str
    settlement_id: str
    from_state: SettlementState | None = None
    to_state: SettlementState
    actor: str
    ts: datetime


class SettlementChargebackRequest(_Strict):
    """BU chargeback rollup for one billing period (D10)."""

    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class SettlementRead(_Strict):
    id: str
    tenant_id: str
    period: str
    cpu_hours: float
    tokens: int
    task_count: int
    amount: Decimal
    currency: str
    state: SettlementState
    confirmed_by: str | None = None
    settled_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


def settlement_to_read(record: SettlementRecord) -> SettlementRead:
    return SettlementRead(
        id=record.id,
        tenant_id=record.tenant_id,
        period=record.period,
        cpu_hours=record.cpu_hours,
        tokens=record.tokens,
        task_count=record.task_count,
        amount=record.amount,
        currency=record.currency,
        state=record.state,
        confirmed_by=record.confirmed_by,
        settled_at=record.settled_at,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )