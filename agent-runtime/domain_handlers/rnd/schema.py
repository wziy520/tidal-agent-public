"""Framework-compatible workflow schema for 大型科技制造企业 workflow definitions.

The shared engine (``tidal/workflow.py``) is being built in parallel.  This module
mirrors the frozen contract of ``plans/specs/13-workflow-framework.md`` section 2 so
the 大型科技制造企业 definitions can be loaded, validated and exercised end-to-end today.  When
the shared engine lands, :class:`WorkflowDef` is field-compatible with it.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

COMMON_STEP_TYPES = frozenset(
    {
        "fetch_context",
        "git_clone",
        "git_push",
        "mcp_call",
        "llm_infer",
        "code_run",
        "doc_transform",
        "data_query",
        "file_sync",
        "notify",
        "approval_gate",
        "artifact_collect",
    }
)


class StepType(str, Enum):  # noqa: UP042 - contract uses str Enum
    FETCH_CONTEXT = "fetch_context"
    GIT_CLONE = "git_clone"
    GIT_PUSH = "git_push"
    MCP_CALL = "mcp_call"
    LLM_INFER = "llm_infer"
    CODE_RUN = "code_run"
    DOC_TRANSFORM = "doc_transform"
    DATA_QUERY = "data_query"
    FILE_SYNC = "file_sync"
    NOTIFY = "notify"
    APPROVAL_GATE = "approval_gate"
    ARTIFACT_COLLECT = "artifact_collect"
    DOMAIN = "domain"


class StepDef(BaseModel):
    """One DAG node.  YAML uses ``in``/``out``/``needs``/``ckpt`` shorthand."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    uses: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    outputs: list[str] = Field(default_factory=list)
    retry: int = Field(default=2, ge=0)
    checkpoint: bool = True
    checkpoint_detail: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    args: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_short_keys(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        raw_in = data.pop("in", None)
        if raw_in is not None:
            data["inputs"] = _normalize_inputs(raw_in)
        raw_out = data.pop("out", None)
        if raw_out is not None:
            data["outputs"] = list(raw_out)
        raw_needs = data.pop("needs", None)
        if raw_needs is not None:
            data["depends_on"] = list(raw_needs)
        raw_ckpt = data.pop("ckpt", True)
        if isinstance(raw_ckpt, str):
            data["checkpoint"] = True
            data["checkpoint_detail"] = raw_ckpt
        else:
            data["checkpoint"] = bool(raw_ckpt)
        return data


def _normalize_inputs(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, (list, tuple)):
        return {str(name): str(name) for name in raw}
    raise ValueError("step inputs must be a list or mapping")


class WorkflowDef(BaseModel):
    """Executable workflow declaration; frozen and DAG-validated on load."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^US-4\d{2}$")
    title: str = Field(min_length=1)
    task_type: Literal["code_dev", "code_eval", "review", "doc", "data"]
    priority: Literal["P0", "P1", "P2"]
    params_schema: dict[str, Any]
    context_refs: list[str] = Field(min_length=1)
    steps: list[StepDef] = Field(min_length=1)
    distribution: list[Literal["git_push", "file_sync", "webhook", "console"]] = Field(min_length=1)
    notification: dict[str, Any]
    clearance: Literal["L1", "L2", "L3", "L4"] = "L2"
    domains: list[str] = Field(default_factory=list)
    checkpoint: str = ""
    version: int = Field(default=1, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _default_needs_previous_step(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            return data
        normalized: list[Any] = []
        for index, step in enumerate(raw_steps):
            if isinstance(step, dict):
                step = dict(step)
                if index > 0 and "needs" not in step and "depends_on" not in step:
                    previous = normalized[index - 1]
                    previous_id = previous.get("id") if isinstance(previous, dict) else previous.id
                    step["needs"] = [previous_id]
            normalized.append(step)
        data["steps"] = normalized
        return data

    @model_validator(mode="after")
    def _validate_dag(self) -> WorkflowDef:
        step_ids = [step.id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError(f"{self.id}: duplicate step ids")
        known = set(step_ids)
        for step in self.steps:
            if not step.uses:
                raise ValueError(f"{self.id}/{step.id}: uses is required")
            unknown = set(step.depends_on) - known
            if unknown:
                raise ValueError(f"{self.id}/{step.id}: unknown dependencies {sorted(unknown)}")
            if step.id in step.depends_on:
                raise ValueError(f"{self.id}/{step.id}: self dependency")
        # Kahn's algorithm: deterministic cycle detection.
        indegree = {step.id: len(step.depends_on) for step in self.steps}
        adjacency: dict[str, list[str]] = {step.id: [] for step in self.steps}
        for step in self.steps:
            for dependency in step.depends_on:
                adjacency[dependency].append(step.id)
        queue = [step.id for step in self.steps if indegree[step.id] == 0]
        visited = 0
        while queue:
            current = queue.pop(0)
            visited += 1
            for child in adjacency[current]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)
        if visited != len(self.steps):
            raise ValueError(f"{self.id}: workflow DAG contains a cycle")
        if not any(step.uses == "common.artifact_collect" for step in self.steps):
            raise ValueError(f"{self.id}: artifact_collect step is required")
        if not any(step.type == "notify" for step in self.steps):
            raise ValueError(f"{self.id}: notify step is required")
        return self

    def step(self, step_id: str) -> StepDef:
        for step in self.steps:
            if step.id == step_id:
                return step
        raise KeyError(step_id)

    def topological_order(self) -> list[str]:
        indegree = {step.id: len(step.depends_on) for step in self.steps}
        adjacency: dict[str, list[str]] = {step.id: [] for step in self.steps}
        for step in self.steps:
            for dependency in step.depends_on:
                adjacency[dependency].append(step.id)
        queue = [step.id for step in self.steps if indegree[step.id] == 0]
        order: list[str] = []
        while queue:
            current = queue.pop(0)
            order.append(current)
            for child in adjacency[current]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)
        return order

    def domain_uses(self) -> list[str]:
        return [
            step.uses.removeprefix("domain.")
            for step in self.steps
            if step.uses and step.uses.startswith("domain.")
        ]

    def common_uses(self) -> list[str]:
        return [
            step.uses.removeprefix("common.")
            for step in self.steps
            if step.uses and step.uses.startswith("common.")
        ]
