"""Runner request/response and run-metadata models (spec 02 section 2.4)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.models import Task, Tenant


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    step: int = Field(ge=0)
    checkpoint_step: int = Field(ge=0)
    # P1-1: the runtime reports where it wrote its last checkpoint so exit 75
    # can be requeued (not failed as ``checkpoint_missing``).
    checkpoint_uri: str | None = None
    state: Literal["running", "finalizing"] = "running"
    tokens_used: int = Field(default=0, ge=0)
    cpu_seconds: float = Field(default=0.0, ge=0.0)
    ts: datetime


class HeartbeatOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    drain: bool
    grace_remaining_s: int
    token_budget_remaining: int | None = None


class PresignRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    key: str = Field(min_length=1)
    method: Literal["PUT", "GET"] = "PUT"
    size: int = Field(default=0, ge=0)


class PresignResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    key: str
    expires_in: int


class DrainRequestIn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: str = Field(min_length=1, max_length=200)
    deadline_s: int = Field(default=120, ge=1, le=3600)


class JobLaunchIn(BaseModel):
    """Scheduler -> runner launch payload (contract section 6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task: Task
    tenant: Tenant

    @model_validator(mode="after")
    def _identity_matches(self) -> JobLaunchIn:
        if self.task.tenant_id != self.tenant.id:
            raise ValueError("task tenant_id does not match tenant.id")
        return self


class JobActionOut(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_name: str
    already_gone: bool = False


class RunMetadata(BaseModel):
    """Attempt-scoped runner bookkeeping that must not pollute the domain Task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    job_name: str | None = None
    namespace: str | None = None
    attempt: int = Field(default=1, ge=1)
    preemptions: int = Field(default=0, ge=0)
    checkpoint_uri: str | None = None
    checkpoint_step: int = Field(default=0, ge=0)
    drain_reason: str | None = None
    drain_deadline_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    last_step: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)
    cpu_seconds: float = Field(default=0.0, ge=0.0)
    retry_after: datetime | None = None
    updated_at: datetime

    def _copy(self, **updates: object) -> RunMetadata:
        return self.model_copy(update=updates)

    def with_job(self, job_name: str | None, namespace: str | None, now: datetime) -> RunMetadata:
        return self._copy(job_name=job_name, namespace=namespace, updated_at=now)

    def with_heartbeat(
        self,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
    ) -> RunMetadata:
        updates: dict[str, object] = {
            "last_heartbeat_at": ts,
            "last_step": step,
            "tokens_used": tokens,
            "cpu_seconds": cpu_seconds,
            "updated_at": now,
        }
        if checkpoint_uri:
            updates["checkpoint_uri"] = checkpoint_uri
        if checkpoint_step is not None and checkpoint_step > 0:
            updates["checkpoint_step"] = max(self.checkpoint_step, checkpoint_step)
        return self._copy(**updates)

    def with_drain(
        self, reason: str, deadline_at: datetime, now: datetime
    ) -> RunMetadata:
        return self._copy(
            drain_reason=reason, drain_deadline_at=deadline_at, updated_at=now
        )

    def with_preemption(self, uri: str | None, step: int, now: datetime) -> RunMetadata:
        updates: dict[str, object] = {
            "preemptions": self.preemptions + 1,
            "updated_at": now,
        }
        if uri is not None:
            updates["checkpoint_uri"] = uri
            updates["checkpoint_step"] = step
        return self._copy(**updates)

    def with_retry_after(self, when: datetime | None, now: datetime) -> RunMetadata:
        return self._copy(retry_after=when, updated_at=now)

    def with_checkpoint(self, uri: str, step: int, now: datetime) -> RunMetadata:
        return self._copy(checkpoint_uri=uri, checkpoint_step=step, updated_at=now)


