"""Adoption / value / showback response shapes (Spec 15 §3).

The console contract (``console/src/api/reviewTypes.ts``) is the source of
truth for field names: ``adoption_rate`` inside trend points,
``time_saved_hours`` / ``feedback_count`` in the value view, and a
``departments`` + ``trend`` showback shape.  ``rows``/``totals`` keep the raw
tenant-level view for audits and are additive.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tidal.models import TaskType


class _Read(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdoptionTrendPoint(_Read):
    date: str
    adoption_rate: float
    adopted: int
    rejected: int


class AdoptionMetrics(_Read):
    period: str
    tenant_id: str | None = None
    adopted: int
    rejected: int
    pending: int
    decided: int
    adoption_rate: float
    # North-star definition (product decision Q3): approvals over everything
    # delivered (SUCCEEDED with a result), not just over the user's decisions.
    delivered: int = 0
    delivery_adoption_rate: float = 0.0
    trend: list[AdoptionTrendPoint]


class ValueByType(_Read):
    task_type: TaskType
    tasks: int
    hours_saved: float


class ValueMetrics(_Read):
    period: str
    tenant_id: str | None = None
    task_count: int
    succeeded_count: int
    adopted_count: int
    coefficient_hours: float
    feedback_hours: float
    hours_saved: float
    time_saved_hours: float
    feedback_tasks: int
    feedback_count: int
    # Adopted-only value (Q3: rejections must not create "saved hours").
    adopted_task_count: int = 0
    adopted_hours_saved: float = 0.0
    # Everything delivered, kept for capacity/ROI views.
    candidate_hours_saved: float = 0.0
    quality_avg: float = 0.0
    usefulness_avg: float = 0.0
    by_task_type: list[ValueByType]


class DepartmentShowback(_Read):
    department: str
    tenant_count: int
    task_count: int
    adopted: int
    adoption_rate: float
    time_saved_hours: float
    quality_avg: float = 0.0


class ShowbackRow(_Read):
    tenant_id: str
    org_unit_id: str
    task_count: int
    succeeded_count: int
    tokens: int
    cpu_hours: float
    hours_saved: float
    adopted: int
    rejected: int
    adoption_rate: float
    quality_avg: float = 0.0


class ShowbackTotals(_Read):
    task_count: int
    succeeded_count: int
    tokens: int
    cpu_hours: float
    hours_saved: float
    adopted: int
    rejected: int
    adoption_rate: float
    quality_avg: float = 0.0


class ShowbackMetrics(_Read):
    period: str
    departments: list[DepartmentShowback]
    trend: list[AdoptionTrendPoint]
    rows: list[ShowbackRow]
    totals: ShowbackTotals