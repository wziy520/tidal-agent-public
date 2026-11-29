"""Distribution record read schemas (US-024/US-025)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from tidal.distribution import DistributionRecord, DistributionTarget

DistributionStateName = Literal[
    "pending", "distributing", "delivered", "failed", "conflict_mr"
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DistributionRead(_Strict):
    id: str
    task_id: str
    owner_uid: str
    target: DistributionTarget
    state: DistributionStateName
    attempts: int
    result_ref: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime


def distribution_to_read(record: DistributionRecord) -> DistributionRead:
    return DistributionRead(
        id=record.id,
        task_id=record.task_id,
        owner_uid=record.owner_uid,
        target=record.target,
        state=record.state,
        attempts=record.attempts,
        result_ref=record.result_ref,
        error=record.error,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )