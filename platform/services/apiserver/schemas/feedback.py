"""User metric feedback schemas (Spec 15 §2)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.models import FeedbackRecord


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FeedbackCreate(_Strict):
    time_saved_hours: float | None = Field(default=None, ge=0.0, le=744.0)
    quality_rating: int | None = Field(default=None, ge=1, le=5)
    usefulness: int | None = Field(default=None, ge=1, le=5)
    suggestions: str = Field(default="", max_length=5_000)

    @model_validator(mode="after")
    def _require_content(self) -> FeedbackCreate:
        if (
            self.time_saved_hours is None
            and self.quality_rating is None
            and self.usefulness is None
            and not self.suggestions.strip()
        ):
            raise ValueError("feedback requires at least one metric or suggestion")
        return self


class FeedbackRead(_Strict):
    id: str
    task_id: str
    tenant_id: str
    owner_uid: str
    time_saved_hours: float | None = None
    quality_rating: int | None = None
    usefulness: int | None = None
    suggestions: str = ""
    created_at: datetime


def feedback_to_read(record: FeedbackRecord) -> FeedbackRead:
    return FeedbackRead(
        id=record.id,
        task_id=record.task_id,
        tenant_id=record.tenant_id,
        owner_uid=record.owner_uid,
        time_saved_hours=record.time_saved_hours,
        quality_rating=record.quality_rating,
        usefulness=record.usefulness,
        suggestions=record.suggestions,
        created_at=record.created_at,
    )