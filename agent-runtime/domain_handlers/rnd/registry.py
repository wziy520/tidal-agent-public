"""Workflow registry: load, validate and route the 66 大型科技制造企业 WorkflowDefs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .handlers import HANDLER_ALIASES
from .params import validate_params
from .schema import COMMON_STEP_TYPES, WorkflowDef

DEFAULT_WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / "workflows" / "rnd"
EXPECTED_WORKFLOW_IDS = tuple(f"US-{number}" for number in range(401, 467))


class WorkflowRegistry:
    """In-memory registry with fail-fast structural and handler validation."""

    def __init__(
        self,
        workflows: dict[str, WorkflowDef],
        handlers: dict[str, Any],
    ) -> None:
        self._workflows = dict(workflows)
        self.handlers = dict(handlers)
        self.validate()

    @classmethod
    def load(
        cls,
        handlers: dict[str, Any] | None = None,
        directory: str | Path | None = None,
    ) -> WorkflowRegistry:
        from .handlers import build_handlers

        handler_map = handlers if handlers is not None else build_handlers()
        root = Path(directory) if directory is not None else DEFAULT_WORKFLOWS_DIR
        if not root.is_dir():
            raise FileNotFoundError(f"workflow directory not found: {root}")
        workflows: dict[str, WorkflowDef] = {}
        for path in sorted(root.glob("*.yaml")):
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError(f"{path}: workflow document must be a mapping")
            items = payload.get("workflows", [payload])
            for item in items:
                workflow = WorkflowDef.model_validate(item)
                if workflow.id in workflows:
                    raise ValueError(f"duplicate workflow id: {workflow.id}")
                workflows[workflow.id] = workflow
        return cls(workflows, handler_map)

    def validate(self) -> None:
        if not self._workflows:
            raise ValueError("no workflows loaded")
        for workflow_id, workflow in self._workflows.items():
            if workflow.id != workflow_id:
                raise ValueError(f"workflow key mismatch: {workflow_id} != {workflow.id}")
            workflow.topological_order()
            for step in workflow.steps:
                uses = step.uses or ""
                if uses.startswith("common."):
                    common_name = uses.removeprefix("common.")
                    if common_name not in COMMON_STEP_TYPES:
                        raise ValueError(f"{workflow.id}/{step.id}: unknown common step {uses}")
                elif uses.startswith("domain."):
                    handler_name = uses.removeprefix("domain.")
                    canonical = HANDLER_ALIASES.get(handler_name, handler_name)
                    if canonical not in self.handlers:
                        raise ValueError(
                            f"{workflow.id}/{step.id}: missing domain handler {handler_name}"
                        )
                else:
                    raise ValueError(f"{workflow.id}/{step.id}: uses must be common.* or domain.*")

    def get(self, workflow_id: str) -> WorkflowDef:
        try:
            return self._workflows[workflow_id]
        except KeyError as exc:
            raise KeyError(f"unknown workflow: {workflow_id}") from exc

    def all(self) -> list[WorkflowDef]:
        return [self._workflows[key] for key in sorted(self._workflows)]

    def workflow_ids(self) -> list[str]:
        return sorted(self._workflows)

    def validate_params(self, workflow_id: str, params: dict[str, Any]) -> dict[str, Any]:
        return validate_params(self.get(workflow_id).params_schema, params)
