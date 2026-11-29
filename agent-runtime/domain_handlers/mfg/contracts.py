"""Framework-aligned workflow contract for the 大型科技制造企业 plugin set.

The shared engine contract (``platform/tidal/workflow.py``, framework spec §2)
is the source of truth.  This module re-exports those frozen models, adds the
small amount of registry validation the 大型科技制造企业 YAML set needs, and defines the
``ArtifactRef`` value object used by the handler support layer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from tidal.distribution import DistributionTarget
from tidal.models import TaskType
from tidal.workflow import (
    ContextRef,
    StepDef,
    StepResult,
    StepStatus,
    StepType,
    WorkflowDef,
    topological_order,
    validate_workflow_params,
)

__all__ = [
    "ArtifactRef",
    "ContextRef",
    "DistributionTarget",
    "StepDef",
    "StepHandler",
    "StepResult",
    "StepStatus",
    "StepType",
    "TaskType",
    "WorkflowDef",
    "WorkflowRegistry",
    "topological_order",
]


@dataclass(frozen=True)
class ArtifactRef:
    """A concrete artifact produced by a domain handler."""

    name: str
    uri: str
    size: int
    sha256: str


@runtime_checkable
class StepHandler(Protocol):
    name: str

    async def execute(self, step: StepDef, ctx: Any) -> StepResult: ...


class WorkflowRegistry:
    """Loads 大型科技制造企业 YAML definitions and validates schema, DAG and handlers."""

    def __init__(
        self,
        workflows: Iterable[WorkflowDef],
        handlers: Mapping[str, StepHandler],
    ) -> None:
        self._handlers = dict(handlers)
        self._by_id: dict[str, WorkflowDef] = {}
        for wf in workflows:
            self._validate(wf)
            if wf.id in self._by_id:
                raise ValueError(f"duplicate workflow id {wf.id}")
            self._by_id[wf.id] = wf

    @classmethod
    def load_dir(
        cls,
        directory: str | Path,
        handlers: Mapping[str, StepHandler],
    ) -> WorkflowRegistry:
        paths = sorted(Path(directory).glob("*.yaml"))
        if not paths:
            raise ValueError(f"no workflow definitions under {directory}")
        workflows = []
        for path in paths:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"{path.name}: workflow definition must be a mapping")
            try:
                workflows.append(WorkflowDef.model_validate(raw))
            except Exception as exc:  # noqa: BLE001 - add file context
                raise ValueError(f"{path.name}: invalid WorkflowDef: {exc}") from exc
        return cls(workflows, handlers)

    @property
    def workflows(self) -> tuple[WorkflowDef, ...]:
        return tuple(self._by_id[k] for k in sorted(self._by_id))

    @property
    def handlers(self) -> Mapping[str, StepHandler]:
        return dict(self._handlers)

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_id))

    def get(self, workflow_id: str) -> WorkflowDef:
        try:
            return self._by_id[workflow_id]
        except KeyError as exc:
            raise KeyError(f"unknown workflow {workflow_id}") from exc

    def topological_order(self, workflow_id: str) -> list[str]:
        return topological_order(self.get(workflow_id).steps)

    def validate_params(self, workflow_id: str, params: Mapping[str, Any]) -> None:
        validate_workflow_params(self.get(workflow_id), params)

    def _validate(self, wf: WorkflowDef) -> None:
        if not wf.steps:
            raise ValueError(f"{wf.id}: workflow has no steps")
        if not wf.distribution:
            raise ValueError(f"{wf.id}: workflow has no distribution target")
        self._validate_schema(wf)
        self._validate_refs(wf)
        self._validate_dag(wf)
        self._validate_handler_presence(wf)
        self._validate_clearance(wf)
        self._validate_notification(wf)

    @staticmethod
    def _validate_schema(wf: WorkflowDef) -> None:
        try:
            Draft202012Validator.check_schema(wf.params_schema)
        except SchemaError as exc:
            raise ValueError(f"{wf.id}: invalid params_schema: {exc.message}") from exc
        if wf.params_schema.get("type") != "object":
            raise ValueError(f"{wf.id}: params_schema must describe an object")
        props = wf.params_schema.get("properties", {})
        required = wf.params_schema.get("required", [])
        if not isinstance(props, dict) or not isinstance(required, list):
            raise ValueError(f"{wf.id}: params_schema properties/required malformed")
        missing = [name for name in required if name not in props]
        if missing:
            raise ValueError(f"{wf.id}: required params not in properties: {missing}")
        if wf.domain_cell is None:
            raise ValueError(f"{wf.id}: domain_cell is required")
        cell = props.get("domain_cell")
        if not cell or wf.domain_cell not in cell.get("enum", []):
            raise ValueError(f"{wf.id}: domain_cell schema must pin {wf.domain_cell}")

    @staticmethod
    def _validate_refs(wf: WorkflowDef) -> None:
        allowed = {"snapshot", "s3", "mcp", "git", "http", "https"}
        for ref in wf.context_refs:
            if ref.scheme not in allowed:
                raise ValueError(f"{wf.id}: unsupported context ref scheme {ref.scheme}")

    @staticmethod
    def _validate_dag(wf: WorkflowDef) -> None:
        try:
            topological_order(wf.steps)
        except Exception as exc:  # noqa: BLE001 - normalise shared errors
            raise ValueError(str(exc)) from exc

    def _validate_handler_presence(self, wf: WorkflowDef) -> None:
        for step in wf.steps:
            if step.type is not StepType.DOMAIN:
                continue
            handler = self._handlers.get(step.handler_name)
            if handler is None:
                raise ValueError(f"{wf.id}: step {step.id} uses unknown handler {step.uses}")
            if not callable(getattr(handler, "execute", None)):
                raise ValueError(f"{wf.id}: handler {step.uses} has no execute()")

    @staticmethod
    def _validate_clearance(wf: WorkflowDef) -> None:
        if wf.clearance == "L4":
            extra = [d.kind for d in wf.distribution if d.kind != "console"]
            if extra:
                raise ValueError(f"{wf.id}: L4 workflows cannot export artifacts: {extra}")
        for target in wf.distribution:
            if target.kind == "file_sync" and not target.path_prefix:
                raise ValueError(f"{wf.id}: file_sync target requires path_prefix")
            if target.kind == "webhook" and not target.webhook_url:
                raise ValueError(f"{wf.id}: webhook target requires webhook_url")

    @staticmethod
    def _validate_notification(wf: WorkflowDef) -> None:
        events = wf.notification.get("events")
        channels = wf.notification.get("channels")
        if not isinstance(events, list) or not events:
            raise ValueError(f"{wf.id}: notification.events required")
        if not isinstance(channels, list) or not channels:
            raise ValueError(f"{wf.id}: notification.channels required")
        allowed = {"im", "email", "inapp"}
        bad = set(channels) - allowed
        if bad:
            raise ValueError(f"{wf.id}: unknown notification channels {sorted(bad)}")