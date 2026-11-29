"""Production workflow host for the sandboxed runtime (spec 13 section 7).

The runtime entrypoint used to execute one legacy handler selected by
``task_type``.  This host is the executable seam the review asked for: it loads
the 135 ``WorkflowDef`` definitions through :class:`WorkflowRegistry`, wires the
shared step library plus the 大型科技制造企业 domain plugins, and runs the shared DAG
engine inside the task sandbox.  Definitions and the legacy handler registry
coexist: a task with no matching workflow keeps the legacy path.

Checkpoint layout matches the runner contract: step blobs and the atomically
replaced ``checkpoint-latest.json`` pointer live under the task prefix in object
storage, and the runtime reports the last step URI through its heartbeat so a
drained (exit 75) Job can resume exactly where it stopped.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from services.runner.workflow_engine import (
    WorkflowContext,
    WorkflowEngine,
    WorkflowRun,
)
from tidal.workflow import WorkflowDef

from tidal_runtime.step_handlers import (
    ApprovalStore,
    build_handlers,
    build_production_handlers,
)
from tidal_runtime.workflow_registry import (
    AmbiguousWorkflow,
    WorkflowRegistry,
)

LOGGER = logging.getLogger("tidal_runtime.workflow_host")

# Wheel layouts put the definitions beside the package; source checkouts keep
# them at ``agent-runtime/workflows``.  Both are supported so the same code runs
# in CI and in the digest-pinned runtime image.
PACKAGE_WORKFLOW_ROOT = Path(__file__).resolve().parent / "workflows"
REPO_WORKFLOW_ROOT = Path(__file__).resolve().parents[1] / "workflows"

CHECKPOINT_PREFIX = "checkpoints/workflow"
CHECKPOINT_LATEST_NAME = "checkpoint-latest.json"
_CHECKPOINT_STEP = re.compile(r"^checkpoint-(\d+)\.bin$")


class WorkflowHostUnavailable(RuntimeError):
    """No workflow definitions are packaged or mounted for this runtime."""


def default_workflow_root() -> Path | None:
    """Return the first directory that carries the 135 definitions."""

    for candidate in (PACKAGE_WORKFLOW_ROOT, REPO_WORKFLOW_ROOT):
        if candidate.is_dir():
            return candidate
    return None


def build_domain_handlers() -> dict[str, Any]:
    """Instantiate every 大型科技制造企业 (55) and 大型科技制造企业 (93) domain plugin."""

    from domain_handlers.mfg import HANDLER_CLASSES as MFG_HANDLER_CLASSES
    from domain_handlers.rnd import build_handlers as build_rnd_handlers

    handlers: dict[str, Any] = {
        handler_class.name: handler_class() for handler_class in MFG_HANDLER_CLASSES
    }
    handlers.update(build_rnd_handlers())
    return handlers


def build_step_handlers(
    *,
    token_provider: Callable[[], str | None] | None = None,
    notifier: Any = None,
    overrides: Mapping[str, Any] | None = None,
    approval_store: ApprovalStore | None = None,
    approval_secret: str | None = None,
) -> dict[str, Any]:
    """Shared step library plus the domain plugin set (production wiring)."""

    kwargs: dict[str, Any] = {
        "notifier": notifier,
        "approval_store": approval_store,
        "approval_secret": approval_secret,
    }
    if token_provider is not None:
        handlers = build_production_handlers(
            token_provider, overrides=overrides, **kwargs
        )
    else:
        handlers = build_handlers(overrides, **kwargs)
    handlers.update(build_domain_handlers())
    return handlers


class RuntimeCheckpointStore:
    """Task-prefix-scoped object store for workflow checkpoints (P2-11)."""

    def __init__(
        self,
        objects: Any,
        *,
        prefix: str = CHECKPOINT_PREFIX,
        on_step_saved: Callable[[int, str], None] | None = None,
    ) -> None:
        self._objects = objects
        self._prefix = prefix
        self._on_step_saved = on_step_saved

    async def put_artifact(
        self, tenant_id: str, task_id: str, name: str, blob: bytes
    ) -> str:
        del tenant_id, task_id  # the object store is already task-prefix bound
        uri = await self._objects.put(f"{self._prefix}/{name}", blob)
        match = _CHECKPOINT_STEP.match(name)
        if match and self._on_step_saved is not None:
            self._on_step_saved(int(match.group(1)), uri)
        return uri

    async def get(self, uri: str) -> bytes:
        return await self._objects.get_uri(uri)


@dataclass(frozen=True)
class WorkflowHost:
    """Executable host: registry + handlers + template for the shared engine."""

    registry: WorkflowRegistry
    handlers: Mapping[str, Any]
    root: Path
    notifier: Any = field(default=None, repr=False)

    def __len__(self) -> int:
        return len(self.registry)

    def find(self, task: Any) -> WorkflowDef | None:
        """Route a task to a workflow; ``None`` keeps the legacy handler path.

        An explicitly named workflow is resolved strictly (an unknown id is a
        submission error).  Type-only routing is best effort: legacy tasks
        share task types with the catalogue and therefore stay legacy instead
        of failing on an ambiguous match.
        """

        params = getattr(task, "params", None) or {}
        explicit = None
        if isinstance(params, Mapping):
            explicit = params.get("workflow_id")
        if explicit:
            return self.registry.get(str(explicit))
        if isinstance(params, Mapping) and params.get("template"):
            # ``template`` is also the legacy doc handler's template name
            # (prd/runbook/...).  Only treat it as a workflow id when the
            # catalogue actually declares it; otherwise keep the legacy path.
            candidate = str(params["template"])
            if candidate in self.registry.ids:
                return self.registry.get(candidate)
        try:
            return self.registry.find(task)
        except AmbiguousWorkflow as exc:
            LOGGER.info(
                "workflow_route_ambiguous_legacy_fallback",
                extra={"error": str(exc)},
            )
            return None

    async def run(
        self,
        workflow: WorkflowDef,
        task: Any,
        ctx: Any,
        *,
        checkpoint_root_uri: str,
        clock: Callable[[], Any] | None = None,
    ) -> WorkflowRun:
        """Execute the DAG inside the sandbox using the runtime context."""

        def _record(step: int, uri: str) -> None:
            ctx.current_step = max(ctx.current_step, step)
            ctx.checkpoint_step = max(ctx.checkpoint_step, step)
            ctx.latest_checkpoint_uri = uri

        store = RuntimeCheckpointStore(ctx.objects, on_step_saved=_record)
        latest_uri = (
            f"{checkpoint_root_uri.rstrip('/')}/{CHECKPOINT_PREFIX}/"
            f"{CHECKPOINT_LATEST_NAME}"
        )
        engine = WorkflowEngine(
            self.handlers,
            store,
            notifier=self.notifier,
            # P1 (iteration 9): step-level audit evidence is forwarded to the
            # runner, so "which step ran / which command executed" is queryable
            # after the sandbox exits.
            audit=getattr(ctx, "audit", None),
            clock=clock,
            checkpoint_latest_uri_for=lambda _tenant, _task: latest_uri,
        )
        def _should_drain() -> bool:
            if ctx.should_drain():
                return True
            heartbeat = getattr(ctx, "heartbeat", None)
            return bool(getattr(heartbeat, "timed_out", False))

        workflow_ctx = WorkflowContext.from_task_context(
            ctx,
            params=getattr(task, "params", None) or {},
            notifier=self.notifier,
            drain_check=_should_drain,
        )
        return await engine.run(workflow, task, workflow_ctx)


def build_workflow_host(
    root: str | Path | None = None,
    *,
    token_provider: Callable[[], str | None] | None = None,
    notifier: Any = None,
    overrides: Mapping[str, Any] | None = None,
) -> WorkflowHost:
    """Load and validate the catalogue; fail fast on an invalid bundle."""

    resolved = Path(root) if root is not None else default_workflow_root()
    if resolved is None or not resolved.is_dir():
        raise WorkflowHostUnavailable(
            "workflow definitions are not installed "
            f"(looked for {PACKAGE_WORKFLOW_ROOT} and {REPO_WORKFLOW_ROOT})"
        )
    handlers = build_step_handlers(
        token_provider=token_provider,
        notifier=notifier,
        overrides=overrides,
    )
    registry = WorkflowRegistry.load(resolved, domain_handlers=handlers)
    LOGGER.info(
        "workflow_host_loaded",
        extra={"workflows": len(registry), "handlers": len(handlers)},
    )
    return WorkflowHost(
        registry=registry, handlers=handlers, root=resolved, notifier=notifier
    )


__all__ = [
    "CHECKPOINT_LATEST_NAME",
    "CHECKPOINT_PREFIX",
    "PACKAGE_WORKFLOW_ROOT",
    "REPO_WORKFLOW_ROOT",
    "RuntimeCheckpointStore",
    "WorkflowHost",
    "WorkflowHostUnavailable",
    "build_domain_handlers",
    "build_step_handlers",
    "build_workflow_host",
    "default_workflow_root",
]