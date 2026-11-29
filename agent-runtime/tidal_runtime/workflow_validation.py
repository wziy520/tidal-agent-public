"""Load-time and submission-time validation for workflow definitions.

The shared registry is the single validation source: DAG shape, handler input
contracts, context-ref syntax, notification/distribution metadata, L4 approval
gates, clearance downgrade prevention and distribution-target resolution.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from tidal.distribution import (
    DistributionTarget,
    infer_distribution_target,
)
from tidal.errors import ValidationError
from tidal.workflow import StepDef, WorkflowDef

DATA_LEVELS = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}
CONTEXT_REF_SCHEMES = frozenset({"snapshot", "s3", "files", "mcp", "git", "http", "https"})
EXPORT_KINDS = frozenset({"git_push", "file_sync", "webhook"})
ALLOWED_NOTIFY_CHANNELS = frozenset({"im", "email", "inapp"})
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MCP_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Shared handler metadata: (required keys, any-of groups).
HANDLER_INPUT_CONTRACTS: dict[str, tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]] = {
    "fetch_context": ((), ()),
    "git_clone": ((), (("repo", "repo_ref", "rtl_repo", "repository"),)),
    "git_push": ((), (("target", "distribution"),)),
    "mcp_call": (("server", "tool"), ()),
    "llm_infer": ((), (("prompt", "messages"),)),
    "code_run": ((), (("command", "cmd"),)),
    "doc_transform": ((), ()),
    "data_query": ((), (("sql", "query"),)),
    "file_sync": (("path_prefix",), (("artifacts", "files"),)),
    "notify": ((), ()),
    "approval_gate": ((), (("approvers",),)),
    "artifact_collect": ((), ()),
}


def validate_handler_inputs(step: StepDef) -> list[str]:
    required, groups = HANDLER_INPUT_CONTRACTS.get(step.handler_name, ((), ()))
    missing = [key for key in required if key not in step.inputs]
    for group in groups:
        if not any(key in step.inputs for key in group):
            missing.append(" | ".join(group))
    return missing


def validate_context_refs(workflow: WorkflowDef) -> None:
    for ref in workflow.context_refs:
        scheme = ref.scheme
        if scheme not in CONTEXT_REF_SCHEMES:
            raise ValidationError(
                f"{workflow.id}: unsupported context ref scheme {scheme!r}"
            )
        if scheme == "mcp":
            server, tool = _parse_mcp(ref.uri)
            if not IDENTIFIER.match(server) or ".." in server:
                raise ValidationError(f"{workflow.id}: invalid mcp server {server!r}")
            if not tool or tool.startswith("/") or "\\" in tool:
                raise ValidationError(f"{workflow.id}: invalid mcp tool path {tool!r}")
            placeholder = re.compile(r"\$\{[^{}]+\}")
            concrete = placeholder.sub("placeholder", tool)
            segments = concrete.split("/")
            if any(not MCP_SEGMENT.match(segment) for segment in segments):
                raise ValidationError(f"{workflow.id}: invalid mcp tool path {tool!r}")


def _parse_mcp(uri: str) -> tuple[str, str]:
    if uri.startswith("mcp://"):
        parsed = urlsplit(uri)
        path = parsed.path
        return parsed.netloc, path[1:] if path.startswith("/") else path
    remainder = uri.split(":", 1)[1] if ":" in uri else uri
    server, _, tool = remainder.partition("#")
    return server, tool or "fetch"


def validate_workflow_metadata(workflow: WorkflowDef) -> None:
    if not workflow.distribution and not workflow.distribution_kinds:
        raise ValidationError(f"{workflow.id}: at least one distribution target is required")
    notification = workflow.notification or {}
    events = notification.get("events")
    channels = notification.get("channels")
    if not isinstance(events, list) or not events:
        raise ValidationError(f"{workflow.id}: notification.events required")
    if channels is not None:
        if not isinstance(channels, list) or not channels:
            raise ValidationError(f"{workflow.id}: notification.channels required")
        bad = set(map(str, channels)) - ALLOWED_NOTIFY_CHANNELS
        if bad:
            raise ValidationError(f"{workflow.id}: unknown notification channels {sorted(bad)}")
    for target in workflow.distribution:
        if target.kind == "file_sync" and not target.path_prefix:
            raise ValidationError(f"{workflow.id}: file_sync target requires path_prefix")
        if target.kind == "webhook" and not target.webhook_url:
            raise ValidationError(f"{workflow.id}: webhook target requires webhook_url")
    if workflow.id.startswith("US-4") and workflow.domains:
        names = {step.handler_name for step in workflow.steps}
        if "artifact_collect" not in names:
            raise ValidationError(f"{workflow.id}: artifact_collect step is required")
        if "notify" not in names:
            raise ValidationError(f"{workflow.id}: notify step is required")


def validate_clearance_gates(workflow: WorkflowDef) -> None:
    if workflow.clearance != "L4":
        return
    gates = [step for step in workflow.steps if step.handler_name == "approval_gate"]
    if not gates:
        raise ValidationError(f"{workflow.id}: L4 workflows require an approval gate")
    dual = False
    for step in gates:
        approvers = step.inputs.get("approvers")
        policy = str(step.inputs.get("policy") or "")
        if isinstance(approvers, str) and approvers.startswith("${"):
            approver_count = 2
        elif isinstance(approvers, (list, tuple)):
            approver_count = len({str(item) for item in approvers if str(item)})
        else:
            approver_count = 0
        if approver_count < 2:
            raise ValidationError(
                f"{workflow.id}/{step.id}: L4 approval gate requires two approvers"
            )
        if policy in {"two_party", "dual_control", "four_eyes"}:
            dual = True
    if not dual:
        raise ValidationError(
            f"{workflow.id}: L4 requires a two-person approval policy"
        )


def validate_step_declarations(workflow: WorkflowDef) -> None:
    for step in workflow.steps:
        if len(set(step.outputs)) != len(step.outputs):
            raise ValidationError(f"{workflow.id}/{step.id}: duplicate outputs")
        if step.type.value == "domain":
            continue
        missing = validate_handler_inputs(step)
        if missing:
            raise ValidationError(
                f"{workflow.id}/{step.id}: missing required inputs: {', '.join(missing)}"
            )


def validate_submission_security(
    workflow: WorkflowDef, params: Mapping[str, Any]
) -> None:
    requested = params.get("data_level")
    if requested is not None:
        level = str(requested).upper()
        if level not in DATA_LEVELS:
            raise ValidationError(f"invalid data_level: {requested!r}")
        if DATA_LEVELS[level] < DATA_LEVELS[workflow.clearance]:
            raise ValidationError(
                "data_level must not be lower than the workflow clearance "
                f"({workflow.clearance})"
            )
    requested_clearance = params.get("clearance")
    if requested_clearance is not None:
        level = str(requested_clearance).upper()
        if level not in DATA_LEVELS:
            raise ValidationError(f"invalid clearance: {requested_clearance!r}")
        if DATA_LEVELS[level] < DATA_LEVELS[workflow.clearance]:
            raise ValidationError(
                "clearance must not be lower than the workflow clearance"
            )
    zone = params.get("zone")
    if workflow.clearance == "L4" and zone not in (None, "", "classified"):
        raise ValidationError("L4 workflows require the classified zone")
    if "distribution" in params:
        _validate_param_distribution(workflow, params["distribution"])
    if "context_refs" in params:
        _validate_param_context_refs(workflow, params["context_refs"])


def _validate_param_distribution(workflow: WorkflowDef, raw: Any) -> None:
    if not isinstance(raw, list):
        raise ValidationError("params distribution must be a list")
    declared = set(workflow.distribution_kinds) | {
        target.kind for target in workflow.distribution
    }
    complete = {target.kind for target in workflow.distribution}
    for item in raw:
        if isinstance(item, str):
            item = {"kind": item}
        if not isinstance(item, Mapping):
            raise ValidationError("distribution target must be an object")
        kind = str(item.get("kind") or "")
        if not kind:
            raise ValidationError("distribution target requires kind")
        if kind not in declared:
            raise ValidationError(
                f"distribution target {kind!r} is not declared by workflow {workflow.id}"
            )
        if workflow.clearance == "L4" and kind in EXPORT_KINDS:
            raise ValidationError("L4 workflows may not export artifacts")
        if kind in complete and kind != "console":
            raise ValidationError(
                f"workflow {workflow.id} already declares a {kind!r} target"
            )
        try:
            DistributionTarget.model_validate(dict(item))
        except Exception as exc:  # noqa: BLE001 - pydantic message is safe
            raise ValidationError(
                f"invalid {kind} distribution target: {exc}"
            ) from exc


def _validate_param_context_refs(workflow: WorkflowDef, raw: Any) -> None:
    if not isinstance(raw, list):
        raise ValidationError("params context_refs must be a list")
    for item in raw:
        uri = item.get("uri") if isinstance(item, Mapping) else item
        if not isinstance(uri, str) or not uri:
            raise ValidationError("context ref must be a non-empty string")
        scheme = uri.split(":", 1)[0].lower()
        if scheme not in CONTEXT_REF_SCHEMES:
            raise ValidationError(f"unsupported context ref scheme: {scheme!r}")
        parsed = urlsplit(uri)
        if parsed.username or parsed.password:
            raise ValidationError("context refs must not embed credentials")
        if ".." in uri:
            raise ValidationError("context refs must not traverse paths")


def resolve_distribution_targets(
    workflow: WorkflowDef, params: Mapping[str, Any]
) -> list[DistributionTarget]:
    """Return authoritative targets: definition targets + completed bare kinds.

    Callers pass the server-validated distribution intake (never raw user
    params).  It may only *complete* kinds the workflow declared without
    details; it can never add or override a complete definition target.
    """

    targets = list(workflow.distribution)
    complete = {target.kind for target in workflow.distribution}
    raw = params.get("distribution") or []
    if raw and not isinstance(raw, list):
        raise ValidationError("params distribution must be a list")
    supplied: dict[str, list[dict[str, Any]]] = {}
    for item in raw:
        if isinstance(item, str):
            item = {"kind": item}
        if not isinstance(item, Mapping):
            raise ValidationError("distribution target must be an object")
        kind = str(item.get("kind") or "")
        if kind:
            supplied.setdefault(kind, []).append(dict(item))
    for kind in workflow.distribution_kinds:
        if kind in complete or kind == "console":
            continue
        candidates = supplied.get(kind) or []
        if not candidates:
            inferred = infer_distribution_target(
                kind,
                params,
                default_file_prefix=f"adopted/{workflow.id}",
            )
            if inferred is None:
                raise ValidationError(
                    f"workflow {workflow.id} requires a {kind} target in task params"
                )
            candidates = [inferred]
        for candidate in candidates:
            targets.append(DistributionTarget.model_validate(candidate))
    return targets


def server_security_context(workflow: WorkflowDef) -> dict[str, Any]:
    """Server-fixed classification fields; task params can never lower them."""

    return {
        "clearance": workflow.clearance,
        "data_level": workflow.clearance,
        "zone": "classified" if workflow.clearance == "L4" else None,
    }