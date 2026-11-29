"""Declarative workflow definitions shared by all 135 enterprise stories.

Spec 13 section 2 freezes the models below.  Workflow definitions are pure
configuration (YAML/JSON); every executable capability lives in the shared
step library or in a domain ``StepHandler`` plugin keyed by ``uses``.

All models are Pydantic ``frozen`` models: updates return a new instance and
never mutate the original.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import Enum
from typing import Any, Literal

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError
from tidal.models import TaskType, require_aware

STEP_STATE_PENDING = "pending"
STEP_STATE_RUNNING = "running"
STEP_STATE_DONE = "done"
STEP_STATE_FAILED = "failed"
STEP_STATE_SKIPPED = "skipped"
STEP_STATES = (
    STEP_STATE_PENDING,
    STEP_STATE_RUNNING,
    STEP_STATE_DONE,
    STEP_STATE_FAILED,
    STEP_STATE_SKIPPED,
)
TERMINAL_STEP_STATES = frozenset({STEP_STATE_DONE, STEP_STATE_SKIPPED})

# Keys reserved for platform routing rather than workflow business params.
RESERVED_PARAM_KEYS = frozenset({"workflow_id", "template", "subscription_id"})
# Routing/classification keys are resolved server-side from the WorkflowDef;
# accepting them from submission params let callers override L4 export rules
# or downgrade data_level (workflow-security audit P0-7).
ROUTING_PARAM_KEYS = frozenset(
    {
        "distribution",
        "context_refs",
        "data_level",
        "zone",
        "clearance",
        "owner_uid",
        "tenant_id",
        "task_type",
    }
)
# Fields inherited by every story through ``params_schema.extends``.
COMMON_ENVELOPE_FIELDS = frozenset(
    {
        "project_space",
        "domain_cell",
        "data_labels",
        "snapshot_uris",
        "deadline",
        "priority",
        "approval_refs",
        "cost_center",
    }
)
SENSITIVE_KEY = re.compile(
    r"(?i)(^|_)(password|secret|api_?key|access_key|private_key|credential)($|_)"
    r"|^token$|_token$|^token_"
)
_LENGTH_RANGE = re.compile(r"^\s*(\d+)\s*\.\.\s*(\d+)\s*$")
_STEP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class StepType(str, Enum):  # noqa: UP042 - contract mandates str, Enum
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
    DOMAIN = "domain"  # domain-specific handler selected by ``uses``


SHARED_STEP_TYPES = frozenset(
    step_type.value for step_type in StepType if step_type is not StepType.DOMAIN
)


class ContextRef(BaseModel):
    """A JIT reference (never data or credentials) resolved by fetch_context.

    Accepts both the shorthand string form (``mcp://server/tool``,
    ``snapshot:s3://...``) and the 13a/13b mapping form
    (``{kind, ref, server, tool}``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    uri: str = Field(min_length=1)
    optional: bool = True
    max_result_bytes: int = Field(default=256 * 1024, gt=0)
    # Additive fields used by the 大型科技制造企业 definitions.
    kind: str | None = None
    ref: str | None = None
    server: str | None = None
    tool: str | None = None
    read_only: bool = True

    @model_validator(mode="before")
    @classmethod
    def _from_raw(cls, value: Any) -> Any:
        if isinstance(value, str):
            return {"uri": value}
        if isinstance(value, Mapping) and "uri" not in value:
            data = dict(value)
            kind = str(data.get("kind") or "")
            ref = str(data.get("ref") or data.get("uri") or "")
            data["uri"] = f"{kind}:{ref}" if kind and ":" not in ref else ref
            return data
        return value

    @property
    def scheme(self) -> str:
        return self.uri.split(":", 1)[0].strip().lower()


class StepStatus(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    SUCCEEDED = "succeeded"
    RETRYABLE = "retryable"
    FATAL = "fatal"
    PREEMPTED = "preempted"
    SUSPENDED = "suspended"
    SKIPPED = "skipped"


class StepResult(BaseModel):
    """Outcome of one step execution (shared handler contract)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: StepStatus
    outputs: dict[str, Any] = Field(default_factory=dict)
    artifacts: dict[str, str] = Field(default_factory=dict)
    tokens_used: int = Field(default=0, ge=0)
    cpu_seconds: float = Field(default=0.0, ge=0.0)
    error: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def ok(
        cls,
        outputs: Mapping[str, Any] | None = None,
        *,
        artifacts: Mapping[str, str] | None = None,
        tokens_used: int = 0,
        cpu_seconds: float = 0.0,
        detail: Mapping[str, Any] | None = None,
    ) -> StepResult:
        return cls(
            status=StepStatus.SUCCEEDED,
            outputs=dict(outputs or {}),
            artifacts=dict(artifacts or {}),
            tokens_used=tokens_used,
            cpu_seconds=cpu_seconds,
            detail=dict(detail or {}),
        )

    @classmethod
    def retryable(cls, error: str, **detail: Any) -> StepResult:
        return cls(status=StepStatus.RETRYABLE, error=error, detail=detail)

    @classmethod
    def fatal(cls, error: str, **detail: Any) -> StepResult:
        return cls(status=StepStatus.FATAL, error=error, detail=detail)

    @classmethod
    def preempted(
        cls, detail: Mapping[str, Any] | None = None, **extra: Any
    ) -> StepResult:
        return cls(
            status=StepStatus.PREEMPTED, detail={**dict(detail or {}), **extra}
        )

    @classmethod
    def suspended(cls, detail: Mapping[str, Any] | None = None) -> StepResult:
        return cls(status=StepStatus.SUSPENDED, detail=dict(detail or {}))


class StepDef(BaseModel):
    """One DAG node.

    YAML written by the 大型科技制造企业 story authors uses shorthand (``uses`` only,
    ``needs``/``in``/``out``/``ckpt``, ``retry: {max: N}``).  The validators
    normalise those spellings into the frozen contract fields without changing
    the public model.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, pattern=_STEP_ID.pattern)
    type: StepType
    uses: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    outputs: list[str] = Field(default_factory=list)
    retry: int = Field(default=2, ge=0, le=10)
    checkpoint: bool = True
    depends_on: list[str] = Field(default_factory=list)
    # Additive declarations from the 13a/13b definitions.
    fan_out: str | None = None
    description: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    checkpoint_detail: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        aliases = {"needs": "depends_on", "in": "inputs", "out": "outputs", "ckpt": "checkpoint"}
        for alias, target in aliases.items():
            if alias in data:
                data.setdefault(target, data.pop(alias))
        uses = data.get("uses")
        raw_type = data.get("type")
        if raw_type is None and isinstance(uses, str):
            data["type"] = _infer_type(uses)
        elif isinstance(raw_type, str) and raw_type not in StepType._value2member_map_:
            if uses is None:
                data["uses"] = raw_type
            data["type"] = _infer_type(raw_type)
        retry = data.get("retry")
        if isinstance(retry, Mapping):
            data["retry"] = retry.get("max", 2)
        checkpoint = data.get("checkpoint")
        if isinstance(checkpoint, str):
            enabled = checkpoint.strip().lower() not in {
                "false",
                "no",
                "off",
                "0",
                "none",
            }
            data["checkpoint"] = enabled
            if enabled:
                data.setdefault("checkpoint_detail", checkpoint)
        inputs = data.get("inputs")
        if isinstance(inputs, (list, tuple)):
            if all(isinstance(item, str) for item in inputs):
                data["inputs"] = {str(item): str(item) for item in inputs}
            else:
                data["inputs"] = {"artifacts": list(inputs)}
        for key in ("outputs", "depends_on"):
            item = data.get(key)
            if isinstance(item, str):
                data[key] = [item]
        return data

    @model_validator(mode="after")
    def _validate_uses(self) -> StepDef:
        if self.type is StepType.DOMAIN and not (self.uses or "").strip():
            raise ValueError("domain steps require uses=<handler name>")
        if self.uses is not None and not self.uses.strip():
            raise ValueError("uses must not be blank")
        return self

    @property
    def handler_name(self) -> str:
        """Return the handler key used to resolve this step."""

        if self.type is StepType.DOMAIN:
            return _strip_handler_prefix(self.uses or "")
        if self.uses:
            return _strip_handler_prefix(self.uses)
        return self.type.value


def _strip_handler_prefix(value: str) -> str:
    for prefix in ("common.", "domain."):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def _infer_type(value: str) -> str:
    name = _strip_handler_prefix(value)
    if name in StepType._value2member_map_ and name != StepType.DOMAIN.value:
        return name
    if name == StepType.DOMAIN.value:
        return StepType.DOMAIN.value
    return StepType.DOMAIN.value


def topological_order(steps: Sequence[StepDef]) -> list[str]:
    """Kahn topological sort with deterministic original-order tie-breaking."""

    ids = [step.id for step in steps]
    if len(set(ids)) != len(ids):
        raise ValidationError("duplicate step id in workflow")
    position = {step_id: index for index, step_id in enumerate(ids)}
    children: dict[str, list[str]] = {step_id: [] for step_id in ids}
    indegree: dict[str, int] = {step_id: 0 for step_id in ids}
    for step in steps:
        for dependency in step.depends_on:
            if dependency not in position:
                raise ValidationError(
                    f"step {step.id!r} depends on unknown step {dependency!r}"
                )
            children[dependency].append(step.id)
            indegree[step.id] += 1
    ready = [(position[step_id], step_id) for step_id in ids if indegree[step_id] == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _index, step_id = heapq.heappop(ready)
        order.append(step_id)
        for child in children[step_id]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, (position[child], child))
    if len(order) != len(ids):
        raise ValidationError("workflow step graph contains a cycle")
    return order


class WorkflowDef(BaseModel):
    """An executable workflow definition (one per enterprise story)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    task_type: TaskType
    params_schema: dict[str, Any] = Field(default_factory=dict)
    context_refs: list[ContextRef] = Field(default_factory=list)
    steps: list[StepDef]
    distribution: list[DistributionTarget] = Field(default_factory=list)
    # Declared distribution *kinds*, including declarative targets that are
    # completed at submission time (e.g. a bare ``git_push``).
    distribution_kinds: list[str] = Field(default_factory=list)
    notification: dict[str, Any] = Field(default_factory=dict)
    clearance: Literal["L1", "L2", "L3", "L4"] = "L2"
    version: int = Field(default=1, ge=1)
    # Additive declarations present in 13a/13b definitions.
    domain_cell: str | None = None
    priority: str | None = None
    window: str | None = None
    checkpoint: str | None = None
    domains: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_graph(self) -> WorkflowDef:
        if not self.steps:
            raise ValueError("workflow requires at least one step")
        try:
            topological_order(self.steps)
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        if self.clearance == "L4":
            exported = set(self.distribution_kinds) | {
                target.kind for target in self.distribution
            }
            if exported & {"git_push", "file_sync"}:
                raise ValueError(
                    "L4 workflows may not export via git_push/file_sync"
                )
            # P2-16: an undeclared git_push/file_sync *step* still exports at
            # runtime, so the step types themselves must be rejected.
            if any(
                step.type in {StepType.GIT_PUSH, StepType.FILE_SYNC}
                for step in self.steps
            ):
                raise ValueError(
                    "L4 workflows may not contain git_push/file_sync steps"
                )
        return self

    @property
    def step_map(self) -> dict[str, StepDef]:
        return {step.id: step for step in self.steps}

    def step(self, step_id: str) -> StepDef:
        try:
            return self.step_map[step_id]
        except KeyError as exc:
            raise ValidationError(f"unknown step: {step_id}") from exc

    def topological_order(self) -> list[str]:
        return topological_order(self.steps)


class WorkflowRun(BaseModel):
    """Frozen execution snapshot checkpointed at every step boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    step_states: dict[
        str, Literal["pending", "running", "done", "failed", "skipped"]
    ] = Field(default_factory=dict)
    current_step: str | None = None
    checkpoint_uri: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)
    started_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_timestamps(self) -> WorkflowRun:
        require_aware(self.started_at, "started_at")
        require_aware(self.updated_at, "updated_at")
        return self

    @classmethod
    def initial(
        cls, task_id: str, workflow: WorkflowDef, now: datetime
    ) -> WorkflowRun:
        require_aware(now)
        return cls(
            task_id=task_id,
            workflow_id=workflow.id,
            step_states={step.id: STEP_STATE_PENDING for step in workflow.steps},
            started_at=now,
            updated_at=now,
        )

    def _copy(self, now: datetime, **updates: Any) -> WorkflowRun:
        require_aware(now)
        return self.model_copy(update={**updates, "updated_at": now})

    def with_step_state(
        self, step_id: str, state: str, now: datetime
    ) -> WorkflowRun:
        if step_id not in self.step_states:
            raise ValidationError(f"unknown step: {step_id}")
        if state not in STEP_STATES:
            raise ValidationError(f"invalid step state: {state}")
        return self._copy(
            now,
            step_states={**self.step_states, step_id: state},
        )

    def with_current_step(
        self, step_id: str | None, now: datetime
    ) -> WorkflowRun:
        if step_id is not None and step_id not in self.step_states:
            raise ValidationError(f"unknown step: {step_id}")
        return self._copy(now, current_step=step_id)

    def with_checkpoint_uri(self, uri: str | None, now: datetime) -> WorkflowRun:
        return self._copy(now, checkpoint_uri=uri)

    def with_artifacts(
        self, updates: Mapping[str, str], now: datetime
    ) -> WorkflowRun:
        return self._copy(now, artifacts={**self.artifacts, **dict(updates)})

    @property
    def is_complete(self) -> bool:
        return bool(self.step_states) and all(
            state in TERMINAL_STEP_STATES for state in self.step_states.values()
        )

    @property
    def is_successful(self) -> bool:
        """True only when every step actually ran and none failed/skipped.

        ``is_complete`` deliberately stays true for SKIPPED (execution has
        finished), but callers deciding "the workflow passed" must not treat a
        skipped gate as success.
        """

        return self.is_complete and all(
            state == STEP_STATE_DONE for state in self.step_states.values()
        )

    @property
    def failed_steps(self) -> tuple[str, ...]:
        return tuple(
            step_id
            for step_id, state in self.step_states.items()
            if state == STEP_STATE_FAILED
        )

    @property
    def pending_steps(self) -> tuple[str, ...]:
        return tuple(
            step_id
            for step_id, state in self.step_states.items()
            if state in {STEP_STATE_PENDING, STEP_STATE_RUNNING}
        )


def _reject_secrets(value: Any, path: str = "") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_name = str(key)
            if key_name != "credential_ref" and SENSITIVE_KEY.search(key_name):
                raise ValidationError(
                    f"params must not contain secrets: {path}{key_name}"
                )
            _reject_secrets(item, f"{path}{key_name}.")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_secrets(item, path)


def _looks_like_json_schema(schema: Mapping[str, Any]) -> bool:
    return (
        "$schema" in schema
        or isinstance(schema.get("properties"), Mapping)
        or schema.get("type") == "object"
    )


def validate_workflow_params(
    workflow: WorkflowDef, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate submission params against the workflow ``params_schema``.

    Supports real JSON Schema and the declarative shorthand used by 13a/13b
    (``extends: CommonEnvelope`` + ``{type, values, len, default}`` field specs).
    Unknown keys and secret-like keys are rejected.
    """

    if not isinstance(params, Mapping):
        raise ValidationError("task params must be an object")
    payload = {str(key): value for key, value in params.items()}
    _reject_secrets(payload)
    routing = sorted(set(payload) & ROUTING_PARAM_KEYS)
    if routing:
        raise ValidationError(
            f"params must not override server-resolved routing keys: {routing}"
        )
    schema = workflow.params_schema or {}
    if not schema:
        return payload
    candidate = {
        key: value
        for key, value in payload.items()
        if key not in RESERVED_PARAM_KEYS
    }
    if _looks_like_json_schema(schema):
        try:
            jsonschema.validate(instance=candidate, schema=dict(schema))
        except jsonschema.ValidationError as exc:
            raise ValidationError(f"params_schema: {exc.message}") from exc
        return payload
    _validate_declarative(schema, candidate)
    return payload


def _validate_declarative(
    schema: Mapping[str, Any], params: Mapping[str, Any]
) -> None:
    extends = schema.get("extends")
    declared = {
        str(key): spec for key, spec in schema.items() if key != "extends"
    }
    allowed = set(declared)
    if extends == "CommonEnvelope":
        allowed |= COMMON_ENVELOPE_FIELDS
    elif extends is not None:
        raise ValidationError(f"unknown params_schema extends: {extends}")
    for key in params:
        if key not in allowed:
            raise ValidationError(f"unknown param: {key}")
    for name, spec in declared.items():
        if not isinstance(spec, Mapping):
            raise ValidationError(f"schema field {name!r} must be an object")
        type_text = str(spec.get("type", "")).strip()
        optional = bool(spec.get("optional")) or bool(spec.get("nullable"))
        if type_text.endswith("|null"):
            optional = True
        if name not in params:
            if "default" in spec or optional:
                continue
            raise ValidationError(f"missing required param: {name}")
        _check_param(name, params[name], spec)


def _check_param(name: str, value: Any, spec: Mapping[str, Any]) -> None:
    type_text = str(spec.get("type", "")).strip()
    lowered = type_text.lower()
    values = spec.get("values")
    if lowered == "enum" and values is None:
        raise ValidationError(f"param {name} declares enum without values")
    if values is not None:
        if lowered.startswith("list") and isinstance(value, (list, tuple)):
            for item in value:
                if item not in values:
                    raise ValidationError(
                        f"param {name} has invalid value: {item!r}"
                    )
        elif value not in values:
            raise ValidationError(f"param {name} has invalid value: {value!r}")
    if lowered in {"str", "string", "uri", "repo", "datetime"}:
        if not isinstance(value, str):
            raise ValidationError(f"param {name} must be a string")
    elif lowered in {"bool", "boolean"}:
        if not isinstance(value, bool):
            raise ValidationError(f"param {name} must be a boolean")
    elif lowered in {"int", "integer"}:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValidationError(f"param {name} must be an integer")
    elif lowered in {"float", "number"}:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValidationError(f"param {name} must be a number")
    elif lowered.startswith("list"):
        if not isinstance(value, (list, tuple)):
            raise ValidationError(f"param {name} must be a list")
        inner = type_text[len("list[") : -1].strip().lower() if type_text.endswith("]") else "str"
        enum_values = spec.get("item_values", values)
        for item in value:
            if inner in {"str", "uri", "repo"} and not isinstance(item, str):
                raise ValidationError(f"param {name} items must be strings")
            if inner == "enum":
                if not isinstance(item, str):
                    raise ValidationError(f"param {name} items must be strings")
                if enum_values is not None and item not in enum_values:
                    raise ValidationError(
                        f"param {name} has invalid value: {item!r}"
                    )
            if inner in {"int", "integer"} and (
                not isinstance(item, int) or isinstance(item, bool)
            ):
                raise ValidationError(f"param {name} items must be integers")
            if inner in {"float", "number"} and (
                not isinstance(item, (int, float)) or isinstance(item, bool)
            ):
                raise ValidationError(f"param {name} items must be numbers")
        _check_size_bounds(name, len(value), spec)
    _check_length(name, value, spec.get("len"))


def _check_size_bounds(name: str, size: int, spec: Mapping[str, Any]) -> None:
    minimum = spec.get("min_items", spec.get("min"))
    maximum = spec.get("max_items", spec.get("max"))
    if minimum is not None and size < int(minimum):
        raise ValidationError(f"param {name} has fewer than {minimum} items")
    if maximum is not None and size > int(maximum):
        raise ValidationError(f"param {name} has more than {maximum} items")


def _check_length(name: str, value: Any, length_spec: Any) -> None:
    if length_spec is None or not isinstance(value, (list, tuple, str)):
        return
    actual = len(value)
    if isinstance(length_spec, int):
        if actual != length_spec:
            raise ValidationError(
                f"param {name} length must be {length_spec} (got {actual})"
            )
        return
    if not isinstance(length_spec, str):
        return
    match = _LENGTH_RANGE.match(length_spec)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        if not low <= actual <= high:
            raise ValidationError(
                f"param {name} length must be {length_spec} (got {actual})"
            )
    elif length_spec.strip().isdigit() and actual != int(length_spec.strip()):
        raise ValidationError(
            f"param {name} length must be {length_spec.strip()} (got {actual})"
        )