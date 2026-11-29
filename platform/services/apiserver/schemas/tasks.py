"""Task request/response schemas with a discriminated ``params`` union."""

from __future__ import annotations

import itertools
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from tidal.distribution import MAX_DISTRIBUTION_TARGETS, DistributionTarget
from tidal.errors import ValidationError
from tidal.models import Task, TaskType
from tidal.selfservice import MAX_MCP_TOOLS, McpToolSelection
from tidal.statemachine import TaskState

REPO_URL_PATTERN = r"^(https://|git@)[^\s]+$"
ARTIFACT_URI_PATTERN = r"^s3://tidal-artifacts/[^\s]+$"
WORKFLOW_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MAX_BATCH_CHILDREN = 100
ClearanceLiteral = Literal["L1", "L2", "L3", "L4"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DistributionParams(_Strict):
    """Delivery targets, JIT context refs and MCP tool selections (section 13)."""

    distribution: list[DistributionTarget] = Field(
        default_factory=list, max_length=MAX_DISTRIBUTION_TARGETS
    )
    context_refs: list[str] = Field(default_factory=list, max_length=100)
    mcp_tools: list[McpToolSelection] = Field(
        default_factory=list, max_length=MAX_MCP_TOOLS
    )


class TaskEnvelopeFields(_Strict):
    title: str = Field(min_length=1, max_length=200)
    priority: int = Field(default=50, ge=0, le=100)
    deadline: datetime | None = None
    deadline_kind: Literal["soft", "hard"] = "soft"
    template_id: str | None = Field(default=None, max_length=64)
    template_version: int | None = Field(default=None, ge=1)
    est_cpu: float = Field(default=2.0, gt=0, le=8)
    est_mem_gb: float = Field(default=4.0, gt=0, le=32)
    est_duration_s: int = Field(default=1800, ge=60, le=86400)


class CodeDevParams(DistributionParams):
    repo_url: str = Field(pattern=REPO_URL_PATTERN, max_length=500)
    ref: str = Field(default="main", max_length=200)
    paths: list[str] = Field(default_factory=list, max_length=200)
    instruction: str = Field(min_length=1, max_length=20000)
    test_command: str | None = Field(default=None, max_length=1000)

    @field_validator("paths")
    @classmethod
    def _no_path_traversal(cls, paths: list[str]) -> list[str]:
        for path in paths:
            if ".." in path.replace("\\", "/").split("/"):
                raise ValueError("paths must not contain '..'")
        return paths


class CodeEvalParams(DistributionParams):
    repo_url: str = Field(pattern=REPO_URL_PATTERN, max_length=500)
    ref: str = Field(default="main", max_length=200)
    eval_suite_uri: str = Field(pattern=ARTIFACT_URI_PATTERN, max_length=500)
    command: str = Field(min_length=1, max_length=1000)
    timeout_s: int = Field(default=1800, ge=60, le=86400)


class ReviewParams(DistributionParams):
    source_uri: str = Field(pattern=ARTIFACT_URI_PATTERN, max_length=500)
    rules: list[str] = Field(min_length=1, max_length=50)
    output_format: Literal["md", "json", "both"] = "both"
    # Distribution targets held back until a human adopts the artifact
    # (Spec 15 §1: code MR-only / files auto-sync happen on adoption).
    adoption_distribution: list[DistributionTarget] = Field(
        default_factory=list, max_length=MAX_DISTRIBUTION_TARGETS
    )


class DocParams(DistributionParams):
    input_uris: list[str] = Field(min_length=1, max_length=100)
    doc_kind: Literal["prd", "report", "manual", "summary", "other"]
    output_format: Literal["md", "docx", "both"] = "both"
    language: str = Field(default="zh-CN", max_length=20)


class DataParams(DistributionParams):
    input_uris: list[str] = Field(min_length=1, max_length=100)
    transform: Literal["dedup", "classify", "aggregate", "extract", "custom"]
    output_format: Literal["jsonl", "csv", "xlsx", "parquet"] = "jsonl"
    read_only: Literal[True] = True
    # US-233 ticket triage: explicit taxonomy; empty means the deterministic
    # default categories.  Extraction kinds select deterministic entities.
    labels: list[str] = Field(default_factory=list, max_length=50)
    extract_fields: list[
        Literal["email", "phone", "amount", "date", "id"]
    ] = Field(default_factory=list, max_length=5)


class CodeDevTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.CODE_DEV]
    params: CodeDevParams


class CodeEvalTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.CODE_EVAL]
    params: CodeEvalParams


class ReviewTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.REVIEW]
    params: ReviewParams


class DocTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.DOC]
    params: DocParams


class DataTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.DATA]
    params: DataParams


class BatchSpec(_Strict):
    """Explicit child list or a Cartesian matrix of parameter values.

    Exactly one of ``items``/``matrix`` is required.  Each expanded variant is
    validated by the same workflow/template contract as a single submission;
    one invalid variant rejects the whole batch (all-or-nothing).
    """

    items: list[dict[str, Any]] | None = None
    matrix: dict[str, list[Any]] | None = None
    max_children: int = Field(default=MAX_BATCH_CHILDREN, ge=1, le=MAX_BATCH_CHILDREN)

    @model_validator(mode="after")
    def _validate_shape(self) -> BatchSpec:
        if (self.items is None) == (self.matrix is None):
            raise ValueError("batch requires exactly one of items or matrix")
        if self.matrix is not None:
            if not self.matrix or any(not values for values in self.matrix.values()):
                raise ValueError("batch matrix axes must be non-empty")
            count = 1
            for values in self.matrix.values():
                count *= len(values)
            if count > self.max_children:
                raise ValueError(
                    f"batch expands to {count} children (max {self.max_children})"
                )
        elif len(self.items or []) > self.max_children:
            raise ValueError(
                f"batch has more than {self.max_children} children"
            )
        return self

    def expand(self, base: dict[str, Any]) -> list[dict[str, Any]]:
        """Return one params dict per child (never mutates ``base``)."""

        if self.items is not None:
            return [{**base, **dict(item)} for item in self.items]
        axes = list((self.matrix or {}).items())
        variants: list[dict[str, Any]] = []
        for combination in itertools.product(*(values for _, values in axes)):
            variant = dict(base)
            for (name, _), value in zip(axes, combination, strict=True):
                variant[name] = value
            variants.append(variant)
        return variants


class TaskSubmitRequest(TaskEnvelopeFields):
    """HTTP boundary shape: ``params`` stay raw until template merge."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "task_type": "code_dev",
                "title": "Fix the flaky test",
                "params": {
                    "repo_url": "https://github.com/example/repo",
                    "instruction": "make the test deterministic",
                    "mcp_tools": [
                        {
                            "connector_id": "A01",
                            "tool": "get_file",
                            "args": {"path": "src/app.py"},
                        }
                    ],
                },
                "priority": 50,
            }
        },
    )

    task_type: TaskType
    params: dict[str, Any]
    # Workflow submission entry (Spec 13 §7): the definition is the contract.
    workflow_id: str | None = Field(
        default=None, pattern=WORKFLOW_ID_PATTERN, max_length=64
    )
    # Server-side classification inputs.  A caller may only raise the floor.
    data_level: ClearanceLiteral | None = None
    clearance: ClearanceLiteral | None = None
    zone: Literal["Z0", "Z1", "Z2", "Z3", "Z4"] | None = None
    reviewer_uid: str | None = Field(default=None, min_length=1, max_length=128)
    batch: BatchSpec | None = None

    @model_validator(mode="after")
    def _validate_submission_mode(self) -> TaskSubmitRequest:
        if self.workflow_id is not None and self.template_id is not None:
            raise ValueError("workflow_id and template_id are mutually exclusive")
        if self.batch is not None and self.workflow_id is None and self.template_id is None:
            raise ValueError("batch submissions require workflow_id or template_id")
        return self


TaskCreateBody = Annotated[
    CodeDevTaskCreate | CodeEvalTaskCreate | ReviewTaskCreate | DocTaskCreate | DataTaskCreate,
    Field(discriminator="task_type"),
]

TaskCreateAdapter: TypeAdapter[Any] = TypeAdapter(TaskCreateBody)


class TaskRead(BaseModel):
    """Serialised task; ``queue_position`` is populated for QUEUED tasks."""

    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    owner_uid: str
    task_type: TaskType
    title: str
    params: dict[str, Any]
    priority: int
    deadline: datetime | None = None
    idempotency_key: str | None = None
    state: TaskState
    attempts: int
    max_attempts: int
    checkpoint_uri: str | None = None
    checkpoint_step: int
    result_uri: str | None = None
    error: str | None = None
    est_cpu: float
    est_mem_gb: float
    est_duration_s: int
    tokens_used: int
    cpu_seconds: float
    # Classification + workflow entry (additive; defaults keep old clients).
    clearance: ClearanceLiteral = "L2"
    data_level: str = "L2"
    workflow_id: str | None = None
    reviewer_uid: str | None = None
    batch_id: str | None = None
    batch_index: int = 0
    batch_size: int = 1
    parent_task_id: str | None = None
    # Spec 15 §1: task detail must expose the review status block (P1-12).
    review_state: Literal[
        "pending", "adopted", "rejected", "adopted_edited"
    ] | None = None
    adopted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    queue_position: int | None = None


def task_to_read(task: Task, queue_position: int | None = None) -> TaskRead:
    return TaskRead(
        id=task.id,
        tenant_id=task.tenant_id,
        owner_uid=task.owner_uid,
        task_type=task.task_type,
        title=task.title,
        params=dict(task.params),
        priority=task.priority,
        deadline=task.deadline,
        idempotency_key=task.idempotency_key,
        state=task.state,
        attempts=task.attempts,
        max_attempts=task.max_attempts,
        checkpoint_uri=task.checkpoint_uri,
        checkpoint_step=task.checkpoint_step,
        result_uri=task.result_uri,
        error=task.error,
        est_cpu=task.est_cpu,
        est_mem_gb=task.est_mem_gb,
        est_duration_s=task.est_duration_s,
        tokens_used=task.tokens_used,
        cpu_seconds=task.cpu_seconds,
        clearance=task.clearance,
        data_level=getattr(task.data_level, "value", str(task.data_level)),
        workflow_id=task.params.get("workflow_id"),
        reviewer_uid=task.reviewer_uid,
        batch_id=task.batch_id,
        batch_index=task.batch_index,
        batch_size=task.batch_size,
        parent_task_id=task.parent_task_id,
        review_state=task.review_state,
        adopted_at=task.adopted_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
        queued_at=task.queued_at,
        started_at=task.started_at,
        finished_at=task.finished_at,
        queue_position=queue_position,
    )


def validate_task_schedule(create: Any, now: datetime) -> None:
    """Reject deadlines that cannot be honoured (injected clock)."""

    if create.deadline is None:
        return
    if create.deadline.tzinfo is None or create.deadline.utcoffset() is None:
        raise ValidationError("deadline must be timezone-aware")
    if create.deadline <= now:
        raise ValidationError("deadline must be in the future")
    if create.deadline_kind == "hard":
        earliest = now.timestamp() + create.est_duration_s
        if create.deadline.timestamp() < earliest:
            raise ValidationError("hard deadline is earlier than now + est_duration_s")


def validate_tenant_uris(create: Any, tenant_id: str) -> None:
    """Reject cross-tenant ``s3://`` references."""

    params = create.params
    uris = list(getattr(params, "input_uris", []) or [])
    if getattr(params, "source_uri", None):
        uris.append(params.source_uri)
    if getattr(params, "eval_suite_uri", None):
        uris.append(params.eval_suite_uri)
    prefix = f"s3://tidal-artifacts/{tenant_id}/"
    for uri in uris:
        if not uri.startswith(prefix):
            raise ValidationError(
                f"artifact uri must be under the tenant prefix {prefix!r}"
            )