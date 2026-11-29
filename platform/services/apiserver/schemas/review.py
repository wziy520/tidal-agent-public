"""Review workbench request/response shapes (Spec 15 §1, contract §9).

Field names mirror the console contract (``console/src/api/reviewTypes.ts``):
``review_state`` (not ``state``) is the canonical decision field, and every
card carries ``id``/``tenant_id``/``owner_uid``/``document_preview`` so the
workbench can render without a second request.  ``state`` is kept as a legacy
alias for older clients.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tidal.models import ReviewItem, ReviewState, RiskLevel, TaskType


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewQueueItemRead(_Strict):
    id: str
    task_id: str
    tenant_id: str
    owner_uid: str
    title: str
    task_type: TaskType
    artifact_uri: str | None = None
    diff_summary: str = ""
    document_preview: str | None = None
    ai_self_review: str = ""
    risk_level: RiskLevel
    review_state: ReviewState
    state: ReviewState
    created_at: datetime
    updated_at: datetime
    adopted_at: datetime | None = None
    rejected_at: datetime | None = None
    rejection_feedback: str | None = None
    # Targets that adoption would deliver to (normalised: code → MR-only).
    distribution: list[dict[str, Any]] = Field(default_factory=list)
    # Delivery receipts written back after adoption (MR URL / commit / URI).
    distribution_receipt: list[dict[str, Any]] = Field(default_factory=list)


class ReviewDetailRead(ReviewQueueItemRead):
    task: dict[str, Any]
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    risk_flags: list[dict[str, Any]] = Field(default_factory=list)
    edited_artifact: str | None = None
    rejection_feedback: str | None = None


class ReviewRejectRequest(_Strict):
    feedback: str = Field(min_length=1, max_length=5_000)
    rerun: bool = False

    @field_validator("feedback")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("feedback must not be blank")
        return value


class ReviewAdoptWithEditsRequest(_Strict):
    edited_artifact: str = Field(min_length=1, max_length=200_000)

    @field_validator("edited_artifact")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("edited_artifact must not be blank")
        return value


def queue_item_to_read(
    item: ReviewItem,
    *,
    document_preview: str | None = None,
    distribution: list[dict[str, Any]] | None = None,
    distribution_receipt: list[dict[str, Any]] | None = None,
) -> ReviewQueueItemRead:
    return ReviewQueueItemRead(
        id=item.id,
        task_id=item.task_id,
        tenant_id=item.tenant_id,
        owner_uid=item.owner_uid,
        title=item.title,
        task_type=item.task_type,
        artifact_uri=item.artifact_uri,
        diff_summary=item.diff_summary,
        document_preview=document_preview,
        ai_self_review=item.ai_self_review,
        risk_level=item.risk_level,
        review_state=item.state,
        state=item.state,
        created_at=item.created_at,
        updated_at=item.updated_at,
        adopted_at=item.adopted_at,
        rejected_at=item.rejected_at,
        rejection_feedback=item.rejection_feedback,
        distribution=list(distribution or []),
        distribution_receipt=list(distribution_receipt or []),
    )


def detail_to_read(
    item: ReviewItem,
    *,
    task: dict[str, Any],
    artifacts: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    risk_flags: list[dict[str, Any]],
    document_preview: str | None = None,
    distribution: list[dict[str, Any]] | None = None,
    distribution_receipt: list[dict[str, Any]] | None = None,
) -> ReviewDetailRead:
    base = queue_item_to_read(
        item,
        document_preview=document_preview,
        distribution=distribution,
        distribution_receipt=distribution_receipt,
    )
    return ReviewDetailRead(
        **base.model_dump(),
        task=task,
        artifacts=artifacts,
        steps=steps,
        risk_flags=risk_flags,
        edited_artifact=item.edited_artifact,
    )