"""Audit and usage response schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AuditEntryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0)
    ts: datetime
    tenant_id: str | None
    actor: str
    action: str
    resource_type: str
    resource_id: str | None
    payload: dict[str, Any]
    request_id: str
    ip: str | None = None
    prev_hash: str
    hash: str


class AuditVerifyResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    checked: int
    first_break_seq: int | None = None
    head_hash: str


class UsageDailyRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    tenant_id: str
    task_count: int
    succeeded: int
    failed: int
    success_rate: float
    tokens_in: int
    tokens_out: int
    cpu_hours: float
    cost_estimate: float