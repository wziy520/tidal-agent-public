"""Workflow registry: load workflows/{mfg,rnd}/*.yaml and route tasks.

Load-time validation covers the DAG (no cycles, valid edges), the params
schema shape and handler existence.  Submission validation runs the
``params_schema`` from the registry's ``validate_submission``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from pydantic import ValidationError as PydanticValidationError
from tidal.distribution import DistributionTarget
from tidal.errors import Conflict, NotFound, TidalError, ValidationError
from tidal.models import TaskType
from tidal.workflow import StepDef, WorkflowDef, validate_workflow_params

from tidal_runtime.step_handlers import SHARED_HANDLER_NAMES
from tidal_runtime.workflow_validation import (
    resolve_distribution_targets,
    server_security_context,
    validate_clearance_gates,
    validate_context_refs,
    validate_step_declarations,
    validate_submission_security,
    validate_workflow_metadata,
)

LOGGER = logging.getLogger("tidal_runtime.workflow_registry")
# Installed wheels carry the definitions as package data (``tidal_runtime/
# workflows``); source checkouts keep them at ``agent-runtime/workflows``.
_PACKAGE_WORKFLOW_ROOT = Path(__file__).resolve().parent / "workflows"
_REPO_WORKFLOW_ROOT = Path(__file__).resolve().parents[1] / "workflows"
DEFAULT_WORKFLOW_ROOT = (
    _PACKAGE_WORKFLOW_ROOT if _PACKAGE_WORKFLOW_ROOT.is_dir() else _REPO_WORKFLOW_ROOT
)
STEP_KEYS = frozenset(StepDef.model_fields) | {
    "needs",
    "in",
    "out",
    "ckpt",
}
WORKFLOW_KEYS = frozenset(WorkflowDef.model_fields)


class WorkflowRegistryError(TidalError):
    code = "workflow_registry_error"
    http_status = 500


class UnknownWorkflow(NotFound):
    code = "unknown_workflow"


class AmbiguousWorkflow(Conflict):
    code = "ambiguous_workflow"


def _strip_prefix(value: str) -> str:
    for prefix in ("common.", "domain."):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


class WorkflowRegistry:
    """Immutable catalog of validated WorkflowDefs."""

    def __init__(self, workflows: Mapping[str, WorkflowDef] | None = None) -> None:
        self._workflows = MappingProxyType(dict(workflows or {}))

    def __len__(self) -> int:
        return len(self._workflows)

    def __iter__(self):
        return iter(self._workflows)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._workflows))

    def get(self, workflow_id: str) -> WorkflowDef:
        try:
            return self._workflows[workflow_id]
        except KeyError as exc:
            raise UnknownWorkflow(f"unknown workflow: {workflow_id}") from exc

    def find(self, task: Any) -> WorkflowDef | None:
        """Route an ADMITTED task; ``None`` means "no workflow, run legacy"."""

        params = getattr(task, "params", None) or {}
        if isinstance(params, Mapping):
            explicit = self._explicit_workflow_id(params)
            if explicit:
                return self.get(explicit)
        raw_type = getattr(task, "task_type", None)
        if raw_type is None:
            return None
        try:
            task_type = TaskType(raw_type)
        except ValueError:
            return None
        matches = self._by_type(task_type)
        if not matches:
            return None
        if len(matches) > 1:
            raise AmbiguousWorkflow(
                "multiple workflows for task_type "
                f"{task_type.value}: {', '.join(sorted(wf.id for wf in matches))}"
            )
        return matches[0]

    def route(
        self,
        task_type: TaskType | str,
        params: Mapping[str, Any] | None = None,
        *,
        workflow_id: str | None = None,
    ) -> WorkflowDef:
        if workflow_id:
            return self.get(workflow_id)
        values = params or {}
        explicit = self._explicit_workflow_id(values)
        if explicit:
            return self.get(explicit)
        resolved_type = TaskType(task_type)
        matches = self._by_type(resolved_type)
        if not matches:
            raise UnknownWorkflow(
                f"no workflow for task_type {resolved_type.value}"
            )
        if len(matches) > 1:
            raise AmbiguousWorkflow(
                "workflow_id is required for task_type "
                f"{resolved_type.value}: {', '.join(sorted(wf.id for wf in matches))}"
            )
        return matches[0]

    def validate_submission(
        self, workflow_id: str, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        workflow = self.get(workflow_id)
        validated = validate_workflow_params(workflow, params)
        _validate_short_schema_bounds(workflow, validated)
        validate_submission_security(workflow, validated)
        return validated

    def server_security_context(self, workflow_id: str) -> dict[str, Any]:
        """Classification fields the server writes onto the Task (P0-4)."""

        return server_security_context(self.get(workflow_id))

    def resolve_distribution(
        self, workflow_id: str, params: Mapping[str, Any]
    ) -> list[DistributionTarget]:
        """Definition targets plus task-completed bare targets (P0-7/P1-7)."""

        return resolve_distribution_targets(self.get(workflow_id), params)

    def catalog(self) -> list[dict[str, Any]]:
        return [
            {
                "id": workflow.id,
                "title": workflow.title,
                "task_type": workflow.task_type.value,
                "clearance": workflow.clearance,
                "version": workflow.version,
                "step_count": len(workflow.steps),
            }
            for workflow in sorted(
                self._workflows.values(), key=lambda item: item.id
            )
        ]

    def _explicit_workflow_id(self, params: Mapping[str, Any]) -> str | None:
        """Resolve an explicitly named workflow; ``template`` is only an alias
        when the catalogue actually declares that id (the legacy doc handler
        also stores a ``template`` param such as ``prd``)."""

        explicit = params.get("workflow_id")
        if explicit:
            return str(explicit)
        candidate = params.get("template")
        if candidate and str(candidate) in self._workflows:
            return str(candidate)
        return None

    def _by_type(self, task_type: TaskType) -> list[WorkflowDef]:
        return sorted(
            (
                workflow
                for workflow in self._workflows.values()
                if workflow.task_type is task_type
            ),
            key=lambda item: item.id,
        )

    # -- loading --------------------------------------------------------
    @classmethod
    def from_directory(
        cls,
        root: str | Path | None = None,
        *,
        domain_handlers: Iterable[str] | Mapping[str, Any] = (),
    ) -> WorkflowRegistry:
        base = Path(root) if root is not None else DEFAULT_WORKFLOW_ROOT
        available = set(SHARED_HANDLER_NAMES)
        available |= {
            _strip_prefix(str(name))
            for name in (
                domain_handlers.keys()
                if isinstance(domain_handlers, Mapping)
                else domain_handlers
            )
        }
        workflows: dict[str, WorkflowDef] = {}
        for path in _workflow_paths(base):
            for document in _load_documents(path):
                workflow = _build_definition(document, path, available)
                if workflow.id in workflows:
                    raise WorkflowRegistryError(
                        f"{path}: duplicate workflow id {workflow.id}"
                    )
                workflows[workflow.id] = workflow
        return cls(workflows)

    @classmethod
    def load(
        cls,
        root: str | Path | None = None,
        *,
        domain_handlers: Iterable[str] | Mapping[str, Any] = (),
    ) -> WorkflowRegistry:
        """Startup entry point; an absent directory yields an empty registry."""

        return cls.from_directory(root, domain_handlers=domain_handlers)


def load_registry(
    root: str | Path | None = None,
    *,
    domain_handlers: Iterable[str] | Mapping[str, Any] = (),
) -> WorkflowRegistry:
    return WorkflowRegistry.load(root, domain_handlers=domain_handlers)


def _workflow_paths(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    paths: list[Path] = []
    for group in ("mfg", "rnd"):
        directory = root / group
        if directory.is_dir():
            paths.extend(sorted(directory.glob("*.yaml")))
            paths.extend(sorted(directory.glob("*.yml")))
    paths.extend(sorted(root.glob("*.yaml")))
    paths.extend(sorted(root.glob("*.yml")))
    return paths


def _load_documents(path: Path) -> list[Mapping[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
        raw_documents = list(yaml.safe_load_all(text))
    except (OSError, yaml.YAMLError) as exc:
        raise WorkflowRegistryError(f"{path}: cannot read workflow: {exc}") from exc
    documents: list[Mapping[str, Any]] = []
    for raw in raw_documents:
        if raw is None:
            continue
        if isinstance(raw, list):
            documents.extend(raw)
        elif isinstance(raw, Mapping) and isinstance(raw.get("workflows"), list):
            documents.extend(raw["workflows"])
        else:
            documents.append(raw)
    for document in documents:
        if not isinstance(document, Mapping):
            raise WorkflowRegistryError(
                f"{path}: each workflow document must be an object"
            )
    return documents


def _build_definition(
    document: Mapping[str, Any], path: Path, available: set[str]
) -> WorkflowDef:
    unknown = sorted(str(key) for key in document if key not in WORKFLOW_KEYS)
    if unknown:
        raise WorkflowRegistryError(
            f"{path}: unknown workflow keys: {', '.join(unknown)}"
        )
    data = {key: value for key, value in document.items() if key in WORKFLOW_KEYS}
    workflow_id = str(data.get("id") or "<unknown>")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise WorkflowRegistryError(
            f"{path}: workflow {workflow_id} requires a non-empty steps list"
        )
    data["steps"] = _normalise_steps(steps, path, workflow_id)
    schema = data.get("params_schema")
    if schema is None:
        data["params_schema"] = {}
    elif not isinstance(schema, Mapping):
        raise WorkflowRegistryError(
            f"{path}: params_schema must be an object for {workflow_id}"
        )
    else:
        _validate_schema(schema, path, workflow_id)
    distribution = data.get("distribution")
    if distribution is not None:
        targets, kinds = _normalise_distribution(distribution, path, workflow_id)
        data["distribution"] = targets
        data["distribution_kinds"] = kinds
    notification = data.get("notification")
    if notification is None:
        data["notification"] = {}
    elif not isinstance(notification, Mapping):
        raise WorkflowRegistryError(
            f"{path}: notification must be an object for {workflow_id}"
        )
    context_refs = data.get("context_refs")
    if context_refs is not None and not isinstance(context_refs, (list, tuple)):
        raise WorkflowRegistryError(
            f"{path}: context_refs must be a list for {workflow_id}"
        )
    try:
        workflow = WorkflowDef.model_validate(data)
    except (PydanticValidationError, ValidationError, ValueError) as exc:
        raise WorkflowRegistryError(
            f"{path}: invalid workflow {workflow_id}: {exc}"
        ) from exc
    for step in workflow.steps:
        name = step.handler_name
        if name not in available:
            raise WorkflowRegistryError(
                f"{path}: workflow {workflow.id} step {step.id} references "
                f"unknown handler {name!r}"
            )
    try:
        validate_context_refs(workflow)
        validate_workflow_metadata(workflow)
        validate_step_declarations(workflow)
        validate_clearance_gates(workflow)
    except ValidationError as exc:
        raise WorkflowRegistryError(f"{path}: {exc}") from exc
    return workflow


def _normalise_steps(
    steps: list[Any], path: Path, workflow_id: str
) -> list[dict[str, Any]]:
    normalised: list[dict[str, Any]] = []
    for index, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise WorkflowRegistryError(
                f"{path}: workflow {workflow_id} step #{index} must be an object"
            )
        unknown = sorted(str(key) for key in step if key not in STEP_KEYS)
        if unknown:
            raise WorkflowRegistryError(
                f"{path}: workflow {workflow_id} step #{index} has unknown keys: "
                f"{', '.join(unknown)}"
            )
        clean = {key: value for key, value in step.items() if key in STEP_KEYS}
        if index > 0 and "depends_on" not in clean and "needs" not in clean:
            raise WorkflowRegistryError(
                f"{path}: workflow {workflow_id} step #{index} ({clean.get('id')!r}) "
                "must declare depends_on/needs explicitly"
            )
        clean["inputs"] = _normalise_inputs(
            clean.get("inputs", clean.get("in")), step_id=str(clean.get("id") or "")
        )
        clean.pop("in", None)
        normalised.append(clean)
    return normalised


def _normalise_inputs(raw: Any, *, step_id: str) -> dict[str, Any]:
    """Resolve the ``in: [name]`` shorthand to ``{name: "${name}"}``.

    Bare identifiers are context/param references (spec 13b).  Artifact-style
    names (``report.json``) stay literal so artifact handlers keep treating
    them as artifact names.
    """

    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if isinstance(raw, (list, tuple)):
        resolved: dict[str, Any] = {}
        for item in raw:
            name = str(item)
            resolved[name] = f"${{{name}}}" if _INPUT_NAME.match(name) else name
        return resolved
    raise WorkflowRegistryError(f"step {step_id!r} inputs must be a list or mapping")


_INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _normalise_distribution(
    distribution: Any, path: Path, workflow_id: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split declared targets into complete targets and declared kinds.

    大型科技制造企业 definitions declare complete targets; 大型科技制造企业 definitions declare bare
    kinds (``git_push``) whose host/repo/branch arrive with the submitted task.
    """

    if not isinstance(distribution, (list, tuple)):
        raise WorkflowRegistryError(
            f"{path}: distribution must be a list for {workflow_id}"
        )
    targets: list[dict[str, Any]] = []
    kinds: list[str] = []
    for item in distribution:
        if isinstance(item, str):
            item = {"kind": item}
        if not isinstance(item, Mapping):
            raise WorkflowRegistryError(
                f"{path}: distribution target must be an object for {workflow_id}"
            )
        if item.get("enabled") is False:
            continue
        kind = str(item.get("kind") or "")
        if kind:
            kinds.append(kind)
        clean = {
            key: value
            for key, value in item.items()
            if key in DistributionTarget.model_fields
        }
        if set(clean) <= {"kind"} and kind in {
            "git_push",
            "file_sync",
            "webhook",
        }:
            # Bare declarative target: details arrive with the submitted task.
            LOGGER.info(
                "workflow_bare_distribution_target",
                extra={"workflow_id": workflow_id, "kind": kind},
            )
            continue
        try:
            DistributionTarget.model_validate(clean)
        except PydanticValidationError as exc:
            raise WorkflowRegistryError(
                f"{path}: invalid distribution target in {workflow_id}: {exc}"
            ) from exc
        targets.append(clean)
    return targets, list(dict.fromkeys(kinds))


def _validate_short_schema_bounds(
    workflow: WorkflowDef, params: Mapping[str, Any]
) -> None:
    """Strengthen the declarative shorthand schema (13b §2.3 hard limits)."""

    schema = workflow.params_schema or {}
    if (
        "$schema" in schema
        or isinstance(schema.get("properties"), Mapping)
        or schema.get("type") == "object"
        or schema.get("extends") is not None
    ):
        return
    for name, spec in schema.items():
        if name not in params or not isinstance(spec, Mapping):
            continue
        value = params[name]
        if isinstance(value, (list, tuple)):
            minimum = spec.get("min")
            maximum = spec.get("max")
            if minimum is not None and len(value) < int(minimum):
                raise ValidationError(f"param {name} requires at least {minimum} items")
            if maximum is not None and len(value) > int(maximum):
                raise ValidationError(f"param {name} allows at most {maximum} items")
            allowed = spec.get("values")
            if isinstance(allowed, list):
                bad = [item for item in value if item not in allowed]
                if bad:
                    raise ValidationError(f"param {name} has invalid values: {bad}")


def _validate_schema(
    schema: Mapping[str, Any], path: Path, workflow_id: str
) -> None:
    if (
        "$schema" in schema
        or isinstance(schema.get("properties"), Mapping)
        or schema.get("type") == "object"
    ):
        return
    extends = schema.get("extends")
    if extends is not None and not isinstance(extends, str):
        raise WorkflowRegistryError(
            f"{path}: params_schema.extends must be a string for {workflow_id}"
        )
    for key, spec in schema.items():
        if key == "extends":
            continue
        if not isinstance(spec, Mapping):
            raise WorkflowRegistryError(
                f"{path}: params_schema field {key!r} must be an object "
                f"for {workflow_id}"
            )