"""Task template schemas and the frozen version record."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tidal.models import TaskType

TemplateScope = Literal["platform", "team", "personal"]
CheckpointUnit = Literal["none", "file", "shard", "class", "repo", "day"]
TrustLevel = Literal["trusted", "untrusted"]
Sensitivity = Literal["public", "internal", "confidential"]


class TemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    display_name: str = Field(min_length=1, max_length=200)
    task_type: TaskType
    scope: TemplateScope = "team"
    params_schema: dict[str, Any]
    defaults: dict[str, Any] = Field(default_factory=dict)
    artifact_schema: dict[str, Any] | None = None
    checkpoint_unit: CheckpointUnit = "none"
    est_cpu: float = Field(default=2.0, gt=0, le=8)
    est_mem_gb: float = Field(default=4.0, gt=0, le=32)
    est_duration_s: int = Field(default=1800, ge=60, le=86400)
    trust_level: TrustLevel = "untrusted"
    # Console presentation metadata (contract-visible, additive).
    description: str = Field(default="", max_length=500)
    roles: list[str] = Field(default_factory=list, max_length=20)
    zero_code: bool = False
    example_params: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[str] = Field(default_factory=list, max_length=50)
    sensitivity: Sensitivity = "internal"


class TemplateRecord(BaseModel):
    """One immutable version row of a template."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    scope: TemplateScope
    tenant_id: str | None = None
    name: str
    display_name: str
    task_type: TaskType
    version: int = Field(ge=1)
    params_schema: dict[str, Any]
    defaults: dict[str, Any] = Field(default_factory=dict)
    artifact_schema: dict[str, Any] | None = None
    checkpoint_unit: CheckpointUnit = "none"
    est_cpu: float
    est_mem_gb: float
    est_duration_s: int
    trust_level: TrustLevel = "untrusted"
    description: str = ""
    roles: list[str] = Field(default_factory=list)
    zero_code: bool = False
    example_params: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[str] = Field(default_factory=list)
    sensitivity: Sensitivity = "internal"
    is_active: bool = True
    created_by: str
    created_at: datetime


class TemplateRead(TemplateRecord):
    """Template response payload (identical shape, kept as a distinct type)."""