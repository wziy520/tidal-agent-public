"""gVisor capacity preflight and trust classification (spec 02 section 3.4).

Untrusted workloads must run under gVisor.  When no RuntimeClass or no node can
host it, admission is *rejected* (:class:`SandboxUnavailable`); the runner must
never silently fall back to runc.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from tidal.errors import UpstreamError
from tidal.models import TaskType
from tidal.workflow import StepType, WorkflowDef

UNTRUSTED_TASK_TYPES = frozenset(
    {TaskType.CODE_DEV, TaskType.CODE_EVAL, TaskType.DATA}
)
# P0-3: a workflow may embed execution/write steps even when its task type is
# review/doc.  Its presence must force gVisor; never downgrade to runc.
UNTRUSTED_WORKFLOW_STEPS = frozenset(
    {StepType.CODE_RUN, StepType.GIT_PUSH, StepType.FILE_SYNC}
)
UNTRUSTED_WORKFLOW_CLEARANCE = frozenset({"L3", "L4"})
EXECUTION_KEYS = (
    "execute",
    "validate_command",
    "shell_command",
    "command",
    "output_patch",
    "write_files",
)
AGENT_SELECTOR = "tidal.io/agent-allowed=true"
SANDBOX_SELECTOR = "tidal.io/sandbox=true,tidal.io/agent-allowed=true"
TRUST_PARAM_KEYS = ("trust_level", "tidal:trust", "tidal.io/trust")
TRUST_UNTRUSTED = "untrusted"
TRUST_READONLY = "trusted_readonly"
TRUST_ALIASES = {
    "untrusted": TRUST_UNTRUSTED,
    "trusted": TRUST_READONLY,
    "trusted_readonly": TRUST_READONLY,
}


class SandboxUnavailable(UpstreamError):
    """No schedulable sandbox capacity for the requested trust level."""

    code = "sandbox_unavailable"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class NodeProbe(Protocol):
    async def runtimeclass_exists(self, name: str) -> bool: ...

    async def count_nodes(self, label_selector: str) -> int: ...


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _requests_execution(values: Mapping[str, Any]) -> bool:
    """A boolean flag must be truthy; a command is any non-empty string."""

    for key in EXECUTION_KEYS:
        value = values.get(key)
        if isinstance(value, str):
            if value.strip():
                return True
        elif _truthy(value):
            return True
    return False


def declared_trust(params: Mapping[str, Any] | None) -> str | None:
    """Read a template-declared trust level merged into the task params."""

    values = params or {}
    for key in TRUST_PARAM_KEYS:
        value = values.get(key)
        if value is not None:
            return str(value)
    return None


def _normalize_declared(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return TRUST_ALIASES[value.strip().lower()]
    except KeyError as exc:
        # Fail closed on unknown declarations instead of rendering runc.
        raise ValueError(f"invalid trust_level: {value!r}") from exc


def classify_trust(
    task_type: TaskType | str,
    params: Mapping[str, Any] | None = None,
    *,
    trust_level: str | None = None,
    workflow: WorkflowDef | None = None,
    workflow_unresolved: bool = False,
) -> str:
    """Return ``"untrusted"`` or ``"trusted_readonly"``.

    The template owns the decision (``trust_level`` argument or a declaration
    merged into params); params can only *escalate* a read-only handler to
    gVisor when they request execution or file writes.  A template/param
    declaration of ``untrusted`` is never downgraded by task params.

    P0-3: the resolved :class:`WorkflowDef` is part of the decision.  Any
    workflow that can execute code or write externally, or that carries L3/L4
    clearance, is untrusted even when the outer task type is review/doc.

    ``workflow_unresolved`` covers the fail-closed case where the submission
    names a workflow but the runner has no catalogue to classify it.  Without
    the definition we cannot prove the task is read-only, so it is untrusted.
    """

    try:
        resolved = TaskType(task_type)
    except ValueError as exc:
        raise ValueError(f"invalid task_type: {task_type!r}") from exc
    declared = trust_level if trust_level is not None else declared_trust(params)
    normalized = _normalize_declared(declared)
    if normalized == TRUST_UNTRUSTED:
        return TRUST_UNTRUSTED
    if workflow_unresolved:
        return TRUST_UNTRUSTED
    if resolved in UNTRUSTED_TASK_TYPES:
        return TRUST_UNTRUSTED
    if _requests_execution(params or {}):
        return TRUST_UNTRUSTED
    if workflow is not None and _workflow_requires_isolation(workflow):
        return TRUST_UNTRUSTED
    return TRUST_READONLY


def _workflow_requires_isolation(workflow: WorkflowDef) -> bool:
    if workflow.clearance in UNTRUSTED_WORKFLOW_CLEARANCE:
        return True
    return any(step.type in UNTRUSTED_WORKFLOW_STEPS for step in workflow.steps)


class SandboxPreflight:
    """Checks RuntimeClass existence and node capacity before Job creation."""

    def __init__(
        self,
        probe: NodeProbe,
        *,
        runtime_class: str = "gvisor",
        agent_selector: str = AGENT_SELECTOR,
        sandbox_selector: str = SANDBOX_SELECTOR,
    ) -> None:
        self._probe = probe
        self._runtime_class = runtime_class
        self._agent_selector = agent_selector
        self._sandbox_selector = sandbox_selector

    async def require_capacity(self, trust: str) -> None:
        if trust not in ("untrusted", "trusted_readonly"):
            raise ValueError(f"invalid trust level: {trust!r}")
        if trust == "trusted_readonly":
            if await self._probe.count_nodes(self._agent_selector) > 0:
                return
            raise SandboxUnavailable("no_agent_capacity")
        if not await self._probe.runtimeclass_exists(self._runtime_class):
            raise SandboxUnavailable("gvisor_runtimeclass_missing")
        if await self._probe.count_nodes(self._sandbox_selector) == 0:
            raise SandboxUnavailable("no_gvisor_capacity")