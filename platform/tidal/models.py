"""Frozen domain models with pure update methods (contract section 2).

Every model is a Pydantic ``frozen`` model: updates return a new instance and
never mutate the original.  Models are clock-injected -- ``now`` is always a
parameter, never read from the system clock.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.errors import ValidationError
from tidal.org import DataLevel
from tidal.statemachine import TERMINAL, TaskState, validate_transition

TITLE_MAX = 200
PRIORITY_MIN = 0
PRIORITY_MAX = 100
GENESIS_HASH = "0" * 64

# --- review workbench (Spec 15 §1/§2) -------------------------------------
ReviewState = Literal["pending", "adopted", "rejected", "adopted_edited"]
RiskLevel = Literal["high", "medium", "low"]
ReviewActionKind = Literal["adopt", "reject", "adopt_with_edits"]
REVIEW_STATES: frozenset[str] = frozenset(
    {"pending", "adopted", "rejected", "adopted_edited"}
)
RISK_LEVELS: frozenset[str] = frozenset({"high", "medium", "low"})
DECIDED_REVIEW_STATES: frozenset[str] = frozenset(
    {"adopted", "rejected", "adopted_edited"}
)


def require_aware(now: datetime, field: str = "now") -> datetime:
    """Return ``now`` if timezone-aware; raise domain ValidationError otherwise."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValidationError(f"{field} must be timezone-aware")
    return now


def _require_aware_value(value: datetime | None, field: str) -> None:
    """Pydantic-validator variant: raise ``ValueError`` so pydantic wraps it."""

    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{field} must be timezone-aware")


def _check_aware_fields(model: Any, fields: tuple[str, ...]) -> None:
    for name in fields:
        _require_aware_value(getattr(model, name, None), name)


class TaskType(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    CODE_DEV = "code_dev"
    CODE_EVAL = "code_eval"
    REVIEW = "review"
    DOC = "doc"
    DATA = "data"


class ResourceUsage(BaseModel):
    """Normalised resource shares used by DRF (spec extension, section 1.2)."""

    model_config = ConfigDict(frozen=True)

    cpu: float = Field(default=0.0, ge=0.0, le=1.0)
    mem: float = Field(default=0.0, ge=0.0, le=1.0)
    cpu_capacity: float = Field(default=1.0, gt=0.0)
    mem_capacity: float = Field(default=1.0, gt=0.0)
    evaluated_at: datetime | None = None


class TaskEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str
    from_state: TaskState
    to_state: TaskState
    ts: datetime
    reason: str = ""
    actor: str = "system"

    @model_validator(mode="after")
    def _validate_ts(self) -> TaskEvent:
        _check_aware_fields(self, ("ts",))
        return self


class Task(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    task_type: TaskType
    title: str = Field(min_length=1, max_length=TITLE_MAX)
    params: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=50, ge=PRIORITY_MIN, le=PRIORITY_MAX)
    deadline: datetime | None = None
    idempotency_key: str | None = None
    state: TaskState = TaskState.DRAFT
    attempts: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=3, gt=0)
    checkpoint_uri: str | None = None
    checkpoint_step: int = Field(default=0, ge=0)
    result_uri: str | None = None
    error: str | None = None
    est_cpu: float = Field(default=2.0, gt=0.0)
    est_mem_gb: float = Field(default=4.0, gt=0.0)
    est_duration_s: int = Field(default=1800, gt=0)
    tokens_used: int = Field(default=0, ge=0)
    cpu_seconds: float = Field(default=0.0, ge=0.0)
    created_at: datetime
    updated_at: datetime
    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # --- additive E1 organisation/ABAC attributes (Spec 10 §8) -------------
    org_unit_id: str | None = None
    project_id: str | None = None
    data_level: DataLevel = DataLevel.L2
    zone: str | None = None
    # --- workflow clearance + reviewer separation (Spec 13, P0-5/P0-7) -----
    # ``clearance`` is the server-resolved workflow floor (L1..L4) and is
    # consumed by the Job spec, egress, distributor and review workbench.
    clearance: Literal["L1", "L2", "L3", "L4"] = "L2"
    reviewer_uid: str | None = None
    # --- additive batch/matrix lineage (US-101/103/106/425) ----------------
    batch_id: str | None = None
    batch_index: int = Field(default=0, ge=0)
    batch_size: int = Field(default=1, ge=1)
    parent_task_id: str | None = None
    # --- additive review workbench state (Spec 15 §1) ----------------------
    review_state: ReviewState | None = None
    adopted_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> Task:
        _check_aware_fields(
            self,
            (
                "created_at",
                "updated_at",
                "deadline",
                "queued_at",
                "started_at",
                "finished_at",
                "adopted_at",
            ),
        )
        return self

    @model_validator(mode="after")
    def _validate_clearance_floor(self) -> Task:
        """The persisted data level can never undercut the workflow clearance."""

        if self.clearance not in {"L1", "L2", "L3", "L4"}:
            raise ValueError(f"invalid clearance: {self.clearance!r}")
        from tidal.clearance import CLEARANCE_RANK

        if CLEARANCE_RANK[self.clearance] > self.data_level.rank:
            raise ValueError(
                f"data_level {self.data_level.value} is below clearance "
                f"{self.clearance}"
            )
        if self.clearance in {"L3", "L4"} and self.reviewer_uid == self.owner_uid:
            raise ValueError("high-clearance tasks require an independent reviewer")
        if self.batch_size < 1 or self.batch_index >= self.batch_size:
            raise ValueError("batch_index must be within batch_size")
        return self

    @property
    def edited_artifact_text(self) -> str | None:
        """Human-edited adoption content, when present (P1-7).

        ``adopt-with-edits`` persists the reviewer's revision in task params so
        every distribution channel (git MR, file sync, changeset preview)
        delivers the edited bytes instead of the original sandbox artifact.
        """

        params = self.params if isinstance(self.params, dict) else {}
        value = params.get("edited_artifact")
        return value if isinstance(value, str) and value.strip() else None

    def result_override_bytes(self) -> bytes | None:
        edited = self.edited_artifact_text
        return edited.encode("utf-8") if edited is not None else None

    def _check_now(self, now: datetime) -> None:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")

    def transition(
        self,
        to: TaskState,
        now: datetime,
        reason: str = "",
        *,
        actor: str = "system",
    ) -> tuple[Task, TaskEvent]:
        """Return ``(new_task, event)`` for a validated state transition."""

        self._check_now(now)
        validate_transition(self.state, to)
        updates: dict[str, Any] = {"state": to, "updated_at": now}
        if to is TaskState.QUEUED and (self.queued_at is None or self.state in TERMINAL):
            # A retry/reschedule starts a fresh queue wait: stale ``queued_at``
            # would otherwise grant unwarranted aging/priority in the scheduler.
            updates["queued_at"] = now
            if self.state in TERMINAL:
                updates["error"] = None
                updates["result_uri"] = None
        if to is TaskState.RUNNING:
            if self.started_at is None:
                updates["started_at"] = now
            if self.state is TaskState.ADMITTED:
                updates["attempts"] = self.attempts + 1
        if to in TERMINAL:
            updates["finished_at"] = now
        elif self.state in TERMINAL:
            # Manual retry / reschedule leaves the terminal state.
            updates["finished_at"] = None
        updated = self.model_copy(update=updates)
        event = TaskEvent(
            task_id=self.id,
            from_state=self.state,
            to_state=to,
            ts=now,
            reason=reason,
            actor=actor,
        )
        return updated, event

    def with_checkpoint(self, uri: str, step: int, now: datetime) -> Task:
        self._check_now(now)
        if not uri:
            raise ValidationError("checkpoint uri must not be empty")
        if step < 0:
            raise ValidationError("checkpoint step must be >= 0")
        return self.model_copy(
            update={"checkpoint_uri": uri, "checkpoint_step": step, "updated_at": now}
        )

    def with_governance(
        self,
        *,
        org_unit_id: str | None = None,
        project_id: str | None = None,
        data_level: DataLevel | str | None = None,
        zone: str | None = None,
        now: datetime,
    ) -> Task:
        """Return a copy carrying the server-resolved ABAC attributes.

        Submission/scheduler paths must use this instead of letting callers
        place routing/classification keys in ``params``; every value here is
        persisted and read back by quota, scheduling and egress enforcement.
        """

        self._check_now(now)
        updates: dict[str, Any] = {"updated_at": now}
        if org_unit_id is not None:
            updates["org_unit_id"] = org_unit_id
        if project_id is not None:
            updates["project_id"] = project_id
        if data_level is not None:
            raw = getattr(data_level, "value", data_level)
            updates["data_level"] = DataLevel(str(raw).upper())
        if zone is not None:
            updates["zone"] = zone
        return self.model_copy(update=updates)

    def with_review(
        self,
        review_state: ReviewState | str,
        now: datetime,
        *,
        adopted_at: datetime | None = None,
    ) -> Task:
        """Return a copy carrying the human review decision (never mutates)."""

        self._check_now(now)
        value = str(getattr(review_state, "value", review_state))
        if value not in REVIEW_STATES:
            raise ValidationError(f"invalid review_state: {review_state!r}")
        if adopted_at is not None:
            require_aware(adopted_at, "adopted_at")
        updates: dict[str, Any] = {
            "review_state": value,
            "updated_at": now,
        }
        if adopted_at is not None:
            updates["adopted_at"] = adopted_at
        return self.model_copy(update=updates)

    def with_usage(self, tokens: int, cpu_seconds: float, now: datetime) -> Task:
        self._check_now(now)
        if tokens < 0:
            raise ValidationError("tokens must be >= 0")
        if cpu_seconds < 0:
            raise ValidationError("cpu_seconds must be >= 0")
        return self.model_copy(
            update={
                "tokens_used": self.tokens_used + tokens,
                "cpu_seconds": self.cpu_seconds + cpu_seconds,
                "updated_at": now,
            }
        )

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL


class TenantQuota(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_concurrent: int = Field(default=20, gt=0)
    daily_cpu_hours: float = Field(default=200.0, gt=0.0)
    daily_tokens: int = Field(default=20_000_000, gt=0)
    weight: float = Field(default=1.0, gt=0.0)
    # --- additive E1 quotas (0 = not enabled) -----------------------------
    storage_gb: float = Field(default=0.0, ge=0.0)
    mcp_calls_per_day: int = Field(default=0, ge=0)
    egress_gb: float = Field(default=0.0, ge=0.0)


class Tenant(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    display_name: str
    kind: Literal["employee", "team", "org_unit"] = "employee"
    namespace: str = Field(min_length=1)
    quota: TenantQuota
    created_at: datetime
    # --- additive E1 governance-tenant binding (Spec 10 §8) ----------------
    org_unit_id: str | None = None
    bu: str | None = None
    data_domain: str | None = None
    sovereignty_profile: str | None = None

    @model_validator(mode="after")
    def _validate_created_at(self) -> Tenant:
        _check_aware_fields(self, ("created_at",))
        return self


class HeadroomSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts: datetime
    margins: dict[str, float]
    headroom: float = Field(ge=0.0, le=1.0)
    window_open: bool = False
    admittable: bool = False
    pool_thresholds: dict[str, float] = Field(default_factory=dict)


class UsageRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    task_id: str
    ts: datetime
    # ``tokens`` is the total; ``tokens_in``/``tokens_out`` carry the
    # prompt/completion split used for showback and settlement pricing.
    tokens: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    cpu_seconds: float = Field(default=0.0, ge=0.0)

    @model_validator(mode="after")
    def _validate_ts(self) -> UsageRecord:
        _check_aware_fields(self, ("ts",))
        return self

    @property
    def attributed_tokens_in(self) -> int:
        """Input tokens, treating legacy total-only rows as all-input."""

        if self.tokens_in or self.tokens_out:
            return self.tokens_in
        return self.tokens

    @property
    def attributed_tokens_out(self) -> int:
        return self.tokens_out


class QueueEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    priority: int = Field(ge=PRIORITY_MIN, le=PRIORITY_MAX)
    deadline: datetime | None = None
    enqueue_seq: int = Field(ge=0)
    queued_at: datetime
    est_cpu: float = Field(gt=0.0)
    est_mem_gb: float = Field(gt=0.0)
    # Extension: backoff / next-window eligibility (PG column ``run_after``).
    run_after: datetime | None = None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> QueueEntry:
        _check_aware_fields(self, ("queued_at", "deadline", "run_after"))
        return self


class AuditEntry(BaseModel):
    """Append-only audit record; ``hash`` chains over ``prev_hash`` + content."""

    model_config = ConfigDict(frozen=True)

    entry_id: str = Field(min_length=1)
    tenant_id: str | None = None
    actor: str
    action: str
    target: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: datetime
    prev_hash: str = ""
    hash: str = ""


class ReviewItem(BaseModel):
    """One reviewable artifact card (product decisions Q11: artifact-level)."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    task_type: TaskType
    title: str = Field(min_length=1, max_length=TITLE_MAX)
    artifact_uri: str | None = None
    diff_summary: str = Field(default="", max_length=10_000)
    ai_self_review: str = Field(default="", max_length=10_000)
    risk_level: RiskLevel = "medium"
    state: ReviewState = "pending"
    edited_artifact: str | None = Field(default=None, max_length=200_000)
    rejection_feedback: str | None = Field(default=None, max_length=5_000)
    created_at: datetime
    updated_at: datetime
    adopted_at: datetime | None = None
    rejected_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> ReviewItem:
        _check_aware_fields(
            self,
            ("created_at", "updated_at", "adopted_at", "rejected_at"),
        )
        return self

    def with_decision(
        self,
        state: ReviewState | str,
        now: datetime,
        *,
        adopted_at: datetime | None = None,
        rejected_at: datetime | None = None,
        edited_artifact: str | None = None,
        rejection_feedback: str | None = None,
    ) -> ReviewItem:
        """Return a decided copy; the stored item itself is never mutated."""

        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        value = str(getattr(state, "value", state))
        if value not in DECIDED_REVIEW_STATES:
            raise ValidationError(f"invalid review decision: {state!r}")
        if adopted_at is not None:
            require_aware(adopted_at, "adopted_at")
        if rejected_at is not None:
            require_aware(rejected_at, "rejected_at")
        updates: dict[str, Any] = {"state": value, "updated_at": now}
        if adopted_at is not None:
            updates["adopted_at"] = adopted_at
        if rejected_at is not None:
            updates["rejected_at"] = rejected_at
        if edited_artifact is not None:
            updates["edited_artifact"] = edited_artifact
        if rejection_feedback is not None:
            updates["rejection_feedback"] = rejection_feedback
        return self.model_copy(update=updates)


class ReviewAction(BaseModel):
    """Frozen audit companion for one adopt/reject/adopt-with-edits action."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    actor_uid: str = Field(min_length=1)
    action: ReviewActionKind
    feedback: str = Field(default="", max_length=5_000)
    rerun: bool = False
    rerun_task_id: str | None = None
    edited_artifact: str | None = Field(default=None, max_length=200_000)
    request_id: str = ""
    created_at: datetime

    @model_validator(mode="after")
    def _validate_created_at(self) -> ReviewAction:
        _check_aware_fields(self, ("created_at",))
        return self


class FeedbackRecord(BaseModel):
    """User-submitted value feedback (Spec 15 §2; product decision Q19)."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    time_saved_hours: float | None = Field(default=None, ge=0.0, le=744.0)
    quality_rating: int | None = Field(default=None, ge=1, le=5)
    usefulness: int | None = Field(default=None, ge=1, le=5)
    suggestions: str = Field(default="", max_length=5_000)
    created_at: datetime

    @model_validator(mode="after")
    def _validate_content(self) -> FeedbackRecord:
        _check_aware_fields(self, ("created_at",))
        if (
            self.time_saved_hours is None
            and self.quality_rating is None
            and self.usefulness is None
            and not self.suggestions.strip()
        ):
            raise ValueError("feedback requires at least one metric or suggestion")
        return self