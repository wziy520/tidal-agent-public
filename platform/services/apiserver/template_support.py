"""Template schema validation, default merging and record helpers.

The module also owns the *submission contract* boundary for the 135 workflow
definitions.  For a task that names a ``workflow_id`` the definition's
``params_schema`` is the single source of truth: the API server validates the
raw submission against it before the task row exists, and the sandbox executes
the same parameters through the shared DAG engine.  Legacy templates remain
backward compatible through the explicit adapter in
:mod:`services.apiserver.handler_contract`, so platform/template/runtime no
longer disagree.
"""

from __future__ import annotations

import copy
import os
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from services.apiserver.handler_contract import ENVELOPE_PARAM_KEYS
from services.apiserver.schemas.templates import (
    TemplateCreate,
    TemplateRead,
    TemplateRecord,
)
from tidal.clearance import (
    enforce_clearance_floor,
    normalise_clearance,
    resolve_clearance,
)
from tidal.distribution import (
    DistributionTarget,
    infer_distribution_target,
)
from tidal.errors import NotFound, ValidationError
from tidal.models import TaskType
from tidal.workflow import (
    RESERVED_PARAM_KEYS,
    WorkflowDef,
    validate_workflow_params,
)

WORKFLOW_DIR_ENV = "TIDAL_WORKFLOW_DIR"
WORKFLOW_SUBDIRS = ("mfg", "rnd")
EXPORT_KINDS = frozenset({"git_push", "file_sync", "webhook"})
CONTEXT_REF_SCHEMES = frozenset(
    {"snapshot", "s3", "files", "mcp", "git", "http", "https"}
)

ALLOWED_SCHEMA_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "items",
        "enum",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "default",
        "description",
        "title",
        "additionalProperties",
        "uniqueItems",
        "minItems",
        "maxItems",
    }
)
_NESTED_KEYS = frozenset({"properties", "items", "additionalProperties"})


def _to_read(record: TemplateRecord) -> TemplateRead:
    return TemplateRead.model_validate(record.model_dump())


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _apply_template_floor(create: Any, record: TemplateRecord) -> Any:
    updates: dict[str, Any] = {}
    for field in ("est_cpu", "est_mem_gb", "est_duration_s"):
        template_value = getattr(record, field)
        if field not in create.model_fields_set:
            updates[field] = template_value
        elif getattr(create, field) < template_value:
            raise ValidationError(f"{field} is below the template minimum")
    return create.model_copy(update=updates)


def _validate_params_schema(schema: dict[str, Any]) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValidationError("params_schema must be an object schema")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValidationError(f"invalid params_schema: {exc.message}") from exc
    _walk_schema(schema)


def _walk_schema(node: Any) -> None:
    if not isinstance(node, dict):
        raise ValidationError("schema nodes must be objects")
    for key, value in node.items():
        if key not in ALLOWED_SCHEMA_KEYS:
            raise ValidationError(f"unsupported schema keyword: {key}")
        if key == "properties":
            if not isinstance(value, dict):
                raise ValidationError("properties must be an object")
            for sub_schema in value.values():
                _walk_schema(sub_schema)
        elif key == "items":
            _walk_schema(value)
        elif key == "additionalProperties":
            if isinstance(value, dict):
                _walk_schema(value)
            elif not isinstance(value, bool):
                raise ValidationError("additionalProperties must be bool or schema")
        elif key in {"enum", "required"}:
            if not isinstance(value, list):
                raise ValidationError(f"{key} must be a list")
        elif key in _NESTED_KEYS:
            continue


def _validate_with_schema(schema: dict[str, Any], params: dict[str, Any]) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(params), key=str)
    if errors:
        raise ValidationError(f"params do not match template schema: {errors[0].message}")


def _record_from_seed(spec: dict[str, Any], now: datetime) -> TemplateRecord:
    return TemplateRecord(
        id=uuid.uuid4().hex,
        scope=spec["scope"],
        tenant_id=spec.get("tenant_id"),
        name=spec["name"],
        display_name=spec["display_name"],
        task_type=TaskType(spec["task_type"]),
        version=1,
        params_schema=copy.deepcopy(spec["params_schema"]),
        defaults=copy.deepcopy(spec.get("defaults", {})),
        artifact_schema=spec.get("artifact_schema"),
        checkpoint_unit=spec.get("checkpoint_unit", "none"),
        est_cpu=spec.get("est_cpu", 2.0),
        est_mem_gb=spec.get("est_mem_gb", 4.0),
        est_duration_s=spec.get("est_duration_s", 1800),
        trust_level=spec.get("trust_level", "untrusted"),
        description=spec.get("description", ""),
        roles=list(spec.get("roles", [])),
        zero_code=bool(spec.get("zero_code", False)),
        example_params=copy.deepcopy(spec.get("example_params", {})),
        artifacts=list(spec.get("artifacts", [])),
        sensitivity=spec.get("sensitivity", "internal"),
        created_by="system:seed",
        created_at=now,
    )


def _check_identity(current: TemplateRecord, payload: TemplateCreate) -> None:
    if (
        payload.name != current.name
        or payload.task_type != current.task_type
        or payload.scope != current.scope
    ):
        raise ValidationError(
            "template name, task_type and scope cannot change between versions"
        )


def _record_from_payload(
    created_by: str,
    payload: TemplateCreate,
    tenant_id: str | None,
    now: datetime,
) -> TemplateRecord:
    return TemplateRecord(
        id=uuid.uuid4().hex,
        scope=payload.scope,
        tenant_id=tenant_id,
        name=payload.name,
        display_name=payload.display_name,
        task_type=payload.task_type,
        version=1,
        params_schema=payload.params_schema,
        defaults=payload.defaults,
        artifact_schema=payload.artifact_schema,
        checkpoint_unit=payload.checkpoint_unit,
        est_cpu=payload.est_cpu,
        est_mem_gb=payload.est_mem_gb,
        est_duration_s=payload.est_duration_s,
        trust_level=payload.trust_level,
        description=payload.description,
        roles=list(payload.roles),
        zero_code=payload.zero_code,
        example_params=copy.deepcopy(payload.example_params),
        artifacts=list(payload.artifacts),
        sensitivity=payload.sensitivity,
        created_by=created_by,
        created_at=now,
    )


# ---------------------------------------------------------------------------
# Workflow catalogue (single source of truth for workflow submissions)
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    # platform/services/apiserver/template_support.py -> repo root
    return Path(__file__).resolve().parents[3]


def default_workflow_root(override: str | Path | None = None) -> Path | None:
    """Resolve the workflow bundle directory.

    Precedence: explicit argument (settings ``TIDAL_WORKFLOW_DIR``) →
    environment → repository/package defaults → deployment mounts.  A missing
    explicit override returns ``None`` instead of silently falling back, so a
    mis-mounted production directory fails closed (the catalogue is empty and
    submission rejects unknown workflow ids).
    """

    candidates: list[Path] = []
    explicit = override if override is not None else os.environ.get(WORKFLOW_DIR_ENV)
    if explicit:
        candidates.append(Path(explicit))
    else:
        candidates.extend(
            (
                _repo_root() / "agent-runtime" / "workflows",
                Path.cwd() / "agent-runtime" / "workflows",
                Path.cwd() / "workflows",
                # Deployment mounts (keep the env override as the primary knob).
                Path("/app/workflows"),
                Path("/etc/tidal/workflows"),
            )
        )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


@dataclass(frozen=True)
class WorkflowSubmission:
    """Server-validated workflow submission."""

    workflow: WorkflowDef
    params: dict[str, Any]
    clearance: str
    distribution: tuple[dict[str, Any], ...]


def _workflow_documents(root: Path) -> Iterable[tuple[Path, dict[str, Any]]]:
    paths: list[Path] = []
    for group in WORKFLOW_SUBDIRS:
        directory = root / group
        if directory.is_dir():
            paths.extend(sorted(directory.glob("*.yaml")))
            paths.extend(sorted(directory.glob("*.yml")))
    paths.extend(sorted(root.glob("*.yaml")))
    paths.extend(sorted(root.glob("*.yml")))
    for path in paths:
        try:
            documents = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as exc:
            raise ValidationError(f"cannot read workflow {path}: {exc}") from exc
        for document in documents:
            if document is None:
                continue
            if isinstance(document, list):
                entries = document
            elif isinstance(document, Mapping) and isinstance(
                document.get("workflows"), list
            ):
                entries = document["workflows"]
            else:
                entries = [document]
            for entry in entries:
                if not isinstance(entry, Mapping):
                    raise ValidationError(
                        f"workflow document in {path} must be an object"
                    )
                yield path, dict(entry)


def _normalise_distribution(
    raw: Any, *, path: Path, workflow_id: str
) -> tuple[list[dict[str, Any]], list[str]]:
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        raise ValidationError(f"{path}: distribution must be a list for {workflow_id}")
    targets: list[dict[str, Any]] = []
    kinds: list[str] = []
    for item in raw:
        if isinstance(item, str):
            item = {"kind": item}
        if not isinstance(item, Mapping):
            raise ValidationError(
                f"{path}: distribution target must be an object for {workflow_id}"
            )
        if item.get("enabled") is False:
            continue
        kind = str(item.get("kind") or "")
        if not kind:
            raise ValidationError(
                f"{path}: distribution target requires kind for {workflow_id}"
            )
        kinds.append(kind)
        clean = {
            key: value
            for key, value in item.items()
            if key in DistributionTarget.model_fields
        }
        if set(clean) <= {"kind"} and kind in EXPORT_KINDS:
            # Bare declarative target: host/repo/branch arrive with submission.
            continue
        try:
            DistributionTarget.model_validate(clean)
        except Exception as exc:  # noqa: BLE001 - pydantic message is safe
            raise ValidationError(
                f"{path}: invalid distribution target in {workflow_id}: {exc}"
            ) from exc
        targets.append(clean)
    return targets, list(dict.fromkeys(kinds))


def _load_workflow(document: dict[str, Any], path: Path) -> tuple[
    WorkflowDef, list[dict[str, Any]], list[str]
]:
    workflow_id = str(document.get("id") or "<unknown>")
    raw = dict(document)
    targets, kinds = _normalise_distribution(
        raw.get("distribution"), path=path, workflow_id=workflow_id
    )
    raw["distribution"] = targets
    raw["distribution_kinds"] = kinds
    raw.setdefault("notification", {"events": ["task.succeeded"]})
    try:
        workflow = WorkflowDef.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 - pydantic message is safe
        raise ValidationError(
            f"{path}: invalid workflow {workflow_id}: {exc}"
        ) from exc
    return workflow, targets, kinds


class WorkflowCatalog:
    """Immutable catalogue loaded from ``agent-runtime/workflows``."""

    def __init__(
        self,
        entries: Mapping[str, tuple[WorkflowDef, list[dict[str, Any]], list[str]]],
    ) -> None:
        self._entries = dict(entries)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    @classmethod
    def load(cls, root: str | Path | None = None) -> WorkflowCatalog:
        base = default_workflow_root(root)
        entries: dict[str, tuple[WorkflowDef, list[dict[str, Any]], list[str]]] = {}
        if base is None or not base.is_dir():
            return cls({})
        for path, document in _workflow_documents(base):
            workflow, targets, kinds = _load_workflow(document, path)
            if workflow.id in entries:
                raise ValidationError(f"{path}: duplicate workflow id {workflow.id}")
            entries[workflow.id] = (workflow, targets, kinds)
        return cls(entries)

    def get(self, workflow_id: str) -> WorkflowDef:
        try:
            return self._entries[str(workflow_id)][0]
        except KeyError as exc:
            raise NotFound(f"unknown workflow: {workflow_id}") from exc

    def has(self, workflow_id: str) -> bool:
        return str(workflow_id) in self._entries

    def list(
        self,
        *,
        task_type: TaskType | str | None = None,
        clearance: str | None = None,
        q: str | None = None,
    ) -> list[WorkflowDef]:
        values = [entry[0] for entry in self._entries.values()]
        if task_type is not None:
            wanted = TaskType(task_type)
            values = [item for item in values if item.task_type is wanted]
        if clearance is not None:
            level = normalise_clearance(clearance)
            values = [item for item in values if item.clearance == level]
        keyword = (q or "").strip().lower()
        if keyword:
            values = [
                item
                for item in values
                if keyword in item.id.lower() or keyword in item.title.lower()
            ]
        return sorted(values, key=lambda item: item.id)

    def catalog(self) -> list[dict[str, Any]]:
        return [self.entry(item) for item in self.list()]

    def entry(self, workflow: WorkflowDef) -> dict[str, Any]:
        return {
            "id": workflow.id,
            "title": workflow.title,
            "task_type": workflow.task_type.value,
            "clearance": workflow.clearance,
            "version": workflow.version,
            "step_count": len(workflow.steps),
            "domain_cell": workflow.domain_cell,
            "window": workflow.window,
            "distribution_kinds": list(self._entries[workflow.id][2]),
            "params_schema": console_schema(workflow.params_schema),
            "example_params": example_params(workflow.params_schema),
        }

    def validate_submission(
        self,
        workflow_id: str,
        params: Mapping[str, Any],
        *,
        requested_clearance: Any = None,
    ) -> WorkflowSubmission:
        """Validate business params and build the canonical runtime params."""

        workflow = self.get(workflow_id)
        if not isinstance(params, Mapping):
            raise ValidationError("task params must be an object")
        business = {
            str(key): value
            for key, value in params.items()
            if str(key) not in ENVELOPE_PARAM_KEYS
            and str(key) not in RESERVED_PARAM_KEYS
        }
        routing = {
            str(key): value
            for key, value in params.items()
            if str(key) in ENVELOPE_PARAM_KEYS
        }
        overrides = sorted(
            set(routing) & {"owner_uid", "tenant_id", "task_type", "zone"}
        )
        if overrides:
            raise ValidationError(
                f"params must not override server-resolved keys: {overrides}"
            )
        validate_workflow_params(workflow, business)
        requested = (
            requested_clearance
            if requested_clearance is not None
            else routing.get("clearance") or routing.get("data_level")
        )
        floor = workflow.clearance
        enforce_clearance_floor(requested, floor)
        level = resolve_clearance(
            requested=requested if requested is not None else floor,
            workflow=workflow,
        )
        distribution = self._resolve_distribution(
            workflow, routing.get("distribution"), business
        )
        if level == "L4" and any(
            item.get("kind") in EXPORT_KINDS for item in distribution
        ):
            raise ValidationError("L4 workflows may not export artefacts")
        canonical: dict[str, Any] = dict(business)
        canonical["workflow_id"] = workflow.id
        if distribution:
            canonical["distribution"] = distribution
        if routing.get("context_refs"):
            canonical["context_refs"] = _validate_context_refs(
                routing["context_refs"]
            )
        if routing.get("mcp_tools"):
            canonical["mcp_tools"] = routing["mcp_tools"]
        if routing.get("adoption_distribution"):
            canonical["adoption_distribution"] = routing["adoption_distribution"]
        if routing.get("subscription_id"):
            canonical["subscription_id"] = routing["subscription_id"]
        return WorkflowSubmission(
            workflow=workflow,
            params=canonical,
            clearance=level,
            distribution=tuple(distribution),
        )

    def _resolve_distribution(
        self,
        workflow: WorkflowDef,
        raw: Any,
        params: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        _, targets, kinds = self._entries[workflow.id]
        if raw is None:
            supplied: dict[str, list[dict[str, Any]]] = {}
        elif not isinstance(raw, list):
            raise ValidationError("params distribution must be a list")
        else:
            supplied = {}
            for item in raw:
                if isinstance(item, str):
                    item = {"kind": item}
                if not isinstance(item, Mapping):
                    raise ValidationError("distribution target must be an object")
                kind = str(item.get("kind") or "")
                if not kind:
                    raise ValidationError("distribution target requires kind")
                supplied.setdefault(kind, []).append(dict(item))
        complete = {item.get("kind") for item in targets}
        declared = set(kinds) | complete
        for kind in supplied:
            if kind not in declared:
                raise ValidationError(
                    f"distribution target {kind!r} is not declared by workflow "
                    f"{workflow.id}"
                )
        resolved = [dict(item) for item in targets]
        for kind in kinds:
            if kind in complete or kind == "console":
                continue
            candidates = supplied.get(kind) or []
            if not candidates:
                # Specification 13/Q4: a bare `git_push` defaults to an MR and
                # a bare `file_sync` to the workflow's adoption prefix.  The
                # coordinates come from the already-validated business params
                # (repo_url/repo/mr_ref ...), never from user-supplied routing.
                inferred = infer_distribution_target(
                    kind,
                    params,
                    default_file_prefix=f"adopted/{workflow.id}",
                )
                if inferred is None:
                    raise ValidationError(
                        f"workflow {workflow.id} requires {kind} distribution details"
                    )
                candidates = [inferred]
            for candidate in candidates:
                try:
                    target = DistributionTarget.model_validate(candidate)
                except Exception as exc:  # noqa: BLE001 - safe message
                    raise ValidationError(
                        f"invalid {kind} distribution target: {exc}"
                    ) from exc
                resolved.append(target.model_dump(mode="json"))
        return resolved


_CATALOG_CACHE: WorkflowCatalog | None = None
_CATALOG_ROOT: str | None = None


def configure_workflow_catalog(root: str | Path | None = None) -> None:
    """Bind the catalogue to the production-configured workflow directory.

    ``create_app`` calls this with ``APISettings.workflow_dir``.  The bundle is
    loaded lazily on the first ``GET /workflows``/submission, but the assembly
    has already proven which directory the deployment will use.  Configuring a
    different root invalidates the cache; configuring the same root is a no-op
    so repeated test app construction does not re-parse 135 YAML files.
    """

    global _CATALOG_CACHE, _CATALOG_ROOT
    resolved = str(root) if root not in (None, "") else None
    if resolved != _CATALOG_ROOT:
        _CATALOG_ROOT = resolved
        _CATALOG_CACHE = None


def get_workflow_catalog(*, refresh: bool = False) -> WorkflowCatalog:
    global _CATALOG_CACHE
    if refresh or _CATALOG_CACHE is None:
        _CATALOG_CACHE = WorkflowCatalog.load(_CATALOG_ROOT)
    return _CATALOG_CACHE


def _validate_context_refs(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValidationError("params context_refs must be a list")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("context refs must be non-empty strings")
        scheme = item.split(":", 1)[0].strip().lower()
        if scheme not in CONTEXT_REF_SCHEMES:
            raise ValidationError(f"unsupported context ref scheme: {scheme!r}")
        values.append(item)
    return values


# -- console-facing schema conversion --------------------------------------


def console_schema(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """Convert the 13a/13b declarative shorthand to the console JSON shape."""

    value = dict(schema or {})
    if isinstance(value.get("properties"), Mapping):
        properties = {
            str(name): _console_field(spec)
            for name, spec in value["properties"].items()
            if isinstance(spec, Mapping)
        }
        return {
            "type": "object",
            "required": [str(item) for item in value.get("required") or []],
            "properties": properties,
        }
    properties = {}
    required = []
    for name, spec in value.items():
        if name == "extends" or not isinstance(spec, Mapping):
            continue
        properties[str(name)] = _console_field(spec)
        if (
            "default" not in spec
            and not spec.get("optional")
            and not spec.get("nullable")
            and not str(spec.get("type", "")).endswith("|null")
        ):
            required.append(str(name))
    return {"type": "object", "required": required, "properties": properties}


_OBJECT_TYPE_SUFFIXES = ("Ref", "Refs", "Spec", "Grid", "Case", "Set", "Scheme", "ParamSet", "dict")
_REF_SAMPLES: dict[str, Any] = {
    "RepoRef": {"url": "git.internal/team/repo.git", "ref": "main"},
    "WeightRef": {"id": "w-1", "sha256": "a" * 64},
    "DatasetRef": {"id": "d-1", "version": "v1"},
    "RosbagRef": {"id": "bag-1"},
    "ScenarioRef": {"id": "scenario-1"},
    "CadRef": {"id": "cad-1"},
    "DeviceRef": {"id": "dev-1"},
    "BoardRef": {"id": "board-1"},
    "FlightLogRef": {"id": "flight-1"},
    "FieldDataRef": {"id": "field-1"},
    "SourceRef": {"id": "source-1"},
    "ArtifactRef": {
        "uri": "s3://tidal-artifacts/tenant/task/a.bin",
        "sha256": "a" * 64,
    },
    "MrRef": {"repo": "git.internal/team/repo.git", "mr_id": 1},
    "FeatureRef": {"id": "f-1", "claim": "feature"},
    "QuantScheme": {"name": "int8"},
    "IspParamSet": {"id": "isp-1"},
    "ThermalCase": {"id": "case-1"},
    "DedupSpec": {"exact": True, "near": True, "threshold": 0.9},
    "ParamGrid": {"kp": [0.1], "kd": [0.1]},
}


def _is_object_type(text: str) -> bool:
    return text == "object" or text.endswith(_OBJECT_TYPE_SUFFIXES)


def _sample_object(text: str) -> dict[str, Any]:
    if text in _REF_SAMPLES:
        return copy.deepcopy(_REF_SAMPLES[text])
    return {"id": f"{text}-1"}


def _console_field(spec: Mapping[str, Any]) -> dict[str, Any]:
    declared = spec.get("type")
    if isinstance(declared, list):
        non_null = [item for item in declared if item != "null"]
        declared = non_null[0] if non_null else "string"
    text = str(declared or "string").strip()
    lowered = text.lower()
    field: dict[str, Any] = {}
    if lowered.startswith("list"):
        field["type"] = "array"
        inner = (
            text[len("list[") : -1].strip()
            if text.endswith("]") and lowered.startswith("list[")
            else "str"
        )
        item: dict[str, Any] = {"type": "string"}
        if inner.lower() == "enum" and isinstance(spec.get("values"), list):
            item["enum"] = [str(value) for value in spec["values"]]
        elif inner.lower() in {"int", "integer"}:
            item = {"type": "number"}
        elif _is_object_type(inner):
            item = {"type": "object"}
        field["items"] = item
        if isinstance(spec.get("min"), int):
            field["minItems"] = spec["min"]
        if isinstance(spec.get("max"), int):
            field["maxItems"] = spec["max"]
    elif lowered == "enum":
        field["type"] = "string"
        if isinstance(spec.get("values"), list):
            field["enum"] = [str(value) for value in spec["values"]]
    elif lowered in {"int", "integer"}:
        field["type"] = "integer"
    elif lowered in {"float", "number"}:
        field["type"] = "number"
    elif lowered in {"bool", "boolean"}:
        field["type"] = "boolean"
    elif lowered == "array":
        field["type"] = "array"
        items = spec.get("items")
        field["items"] = (
            _console_field(items) if isinstance(items, Mapping) else {"type": "string"}
        )
        if isinstance(spec.get("minItems"), int):
            field["minItems"] = spec["minItems"]
        if isinstance(spec.get("maxItems"), int):
            field["maxItems"] = spec["maxItems"]
    elif _is_object_type(text):
        field["type"] = "object"
    else:
        field["type"] = "string"
    for key in ("default", "description", "title", "minimum", "maximum"):
        if key in spec:
            field[key] = spec[key]
    if isinstance(spec.get("len"), int):
        field["minLength"] = spec["len"]
        field["maxLength"] = spec["len"]
    return field


def _sample_value(spec: Mapping[str, Any]) -> Any:
    if "default" in spec:
        return copy.deepcopy(spec["default"])
    declared = spec.get("type")
    if isinstance(declared, list):
        declared = next((item for item in declared if item != "null"), "string")
    text = str(declared or "string").strip()
    lowered = text.lower()
    if lowered.startswith("list"):
        inner = text[len("list[") : -1].strip() if text.endswith("]") else "str"
        count = max(1, int(spec.get("min", 1)))
        if isinstance(spec.get("values"), list) and spec["values"]:
            return [spec["values"][index % len(spec["values"])] for index in range(count)]
        if _is_object_type(inner):
            return [_sample_object(inner) for _ in range(count)]
        return [_sample_value({"type": inner}) for _ in range(count)]
    if isinstance(spec.get("values"), list) and spec["values"]:
        return spec["values"][0]
    if isinstance(spec.get("enum"), list) and spec["enum"]:
        return spec["enum"][0]
    if lowered in {"int", "integer"}:
        return int(spec.get("minimum", 1))
    if lowered in {"float", "number"}:
        return float(spec.get("minimum", 1.0))
    if lowered in {"bool", "boolean"}:
        return True
    if lowered == "array":
        items = spec.get("items")
        count = int(spec.get("minItems", 1))
        sample = (
            _sample_value(items)
            if isinstance(items, Mapping)
            else "sample"
        )
        return [copy.deepcopy(sample) for _ in range(max(1, count))]
    if lowered == "object" and isinstance(spec.get("properties"), Mapping):
        properties = spec["properties"]
        required = spec.get("required") or [
            name
            for name, child in properties.items()
            if isinstance(child, Mapping) and "default" in child
        ]
        return {
            str(name): _sample_value(properties[name])
            for name in required
            if isinstance(properties.get(name), Mapping)
        }
    if _is_object_type(text):
        return _sample_object(text)
    if spec.get("format") == "uri":
        return "s3://tidal-artifacts/tenant/example"
    return "sample"


_REPO_URL_KEYS = frozenset(
    {"repo_url", "repository_url", "git_url", "clone_url"}
)


def _sample_field(name: str, spec: Mapping[str, Any]) -> Any:
    """Readable examples for fields whose value must be a real reference.

    A generic ``sample`` string cannot be parsed as a git repository, so a
    workflow that defaults its bare ``git_push`` target to MR would be
    unsubmittable from the console's example values.  The example is still a
    placeholder host; the user replaces it before the first real submission.
    """

    if name in _REPO_URL_KEYS and "default" not in spec:
        return "https://git.example.com/org/repo.git"
    return _sample_value(spec)


def example_params(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    value = dict(schema or {})
    if isinstance(value.get("properties"), Mapping):
        required = set(value.get("required") or [])
        return {
            str(name): _sample_field(str(name), spec)
            for name, spec in value["properties"].items()
            if isinstance(spec, Mapping)
            and (name in required or "default" in spec)
        }
    result: dict[str, Any] = {}
    for name, spec in value.items():
        if name == "extends" or not isinstance(spec, Mapping):
            continue
        if (
            "default" in spec
            or spec.get("optional")
            or spec.get("nullable")
            or str(spec.get("type", "")).endswith("|null")
        ):
            continue
        result[str(name)] = _sample_field(str(name), spec)
    return result
