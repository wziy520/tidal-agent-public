"""Task spec loaded from the runner-mounted ConfigMap (``/etc/tidal/task.json``)."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError
from tidal.models import TaskType

from tidal_runtime.canonical import sha256_json
from tidal_runtime.errors import FatalError

DEFAULT_MODEL_ALIAS = "deepseek-v4.1-flash-1017"


class TaskSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    owner_uid: str = ""
    task_type: TaskType
    title: str = ""
    params: dict = Field(default_factory=dict)
    attempt: int = Field(default=1, ge=1)
    checkpoint_uri: str | None = None
    checkpoint_step: int = Field(default=0, ge=0)
    est_duration_s: int = Field(default=1800, gt=0)
    active_deadline_s: int = Field(default=3600, gt=0)
    model_alias: str = DEFAULT_MODEL_ALIAS
    allowed_mcp_tools: tuple[str, ...] = ()
    clearance: str = ""
    data_level: str = ""
    zone: str = ""

    def compute_input_hash(self) -> str:
        return sha256_json(
            {
                "task_type": self.task_type.value,
                "params": self.params,
            }
        )


class TaskView(BaseModel):
    """Read-only slice exposed to handlers via ``TaskContext``."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    id: str
    tenant_id: str
    owner_uid: str = ""
    task_type: TaskType
    params: dict
    attempt: int
    checkpoint_step: int
    model_alias: str
    allowed_mcp_tools: tuple[str, ...]
    active_deadline_s: int
    input_hash: str
    checkpoint_uri: str | None = None
    clearance: str = ""
    data_level: str = ""
    zone: str = ""

    @classmethod
    def from_spec(cls, spec: TaskSpec) -> TaskView:
        return cls(
            id=spec.id,
            tenant_id=spec.tenant_id,
            owner_uid=spec.owner_uid,
            task_type=spec.task_type,
            params=dict(spec.params),
            attempt=spec.attempt,
            checkpoint_step=spec.checkpoint_step,
            checkpoint_uri=spec.checkpoint_uri,
            model_alias=spec.model_alias,
            allowed_mcp_tools=spec.allowed_mcp_tools,
            active_deadline_s=spec.active_deadline_s,
            input_hash=spec.compute_input_hash(),
            clearance=spec.clearance,
            data_level=spec.data_level,
            zone=spec.zone,
        )


def load_task_spec(path: str | Path) -> TaskSpec:
    """Read and validate the task spec; any problem is fatal (exit 1)."""

    try:
        raw = Path(path).read_text(encoding="utf-8")
        return TaskSpec.model_validate_json(raw)
    except (OSError, PydanticValidationError) as exc:
        raise FatalError(f"task_spec_invalid: {exc}") from exc