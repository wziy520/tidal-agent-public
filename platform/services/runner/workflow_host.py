"""Runner-side workflow catalogue loader (spec 13 section 7).

The runner does not execute workflow steps itself — the sandboxed Job does.
It does need the validated catalogue for two production decisions:

* routing: ``workflow_id``/``task_type`` -> :class:`WorkflowDef`;
* trust: the launcher forces gVisor when a workflow embeds execution or
  write steps or carries L3/L4 clearance (P0-3).

The catalogue lives in the agent-runtime package (definitions + domain
plugins).  When that package is co-installed the runner loads it at startup;
otherwise tasks that explicitly name a workflow are treated as unresolved and
the launcher fails closed to the untrusted sandbox.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

LOGGER = logging.getLogger(__name__)


class ProductionWorkflowCatalog:
    """Strict routing for explicit workflows; legacy tasks stay workflow-less.

    ``WorkflowRegistry.find`` raises ``AmbiguousWorkflow`` when a ``task_type``
    maps to more than one story.  Legacy submissions share those task types,
    so ambiguity must fall back to the legacy handler rather than failing the
    launch.  An explicitly named workflow is always resolved strictly: an
    unknown id is a submission error and must never downgrade trust.
    """

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def find(self, task: Any) -> Any | None:
        params = getattr(task, "params", None) or {}
        explicit = None
        if isinstance(params, Mapping):
            explicit = params.get("workflow_id")
        if explicit:
            return self._registry.get(str(explicit))
        if isinstance(params, Mapping) and params.get("template"):
            # ``template`` is the legacy doc handler's template name
            # (prd/runbook/...), not a workflow id unless the catalogue
            # actually declares it.
            candidate = str(params["template"])
            if candidate in self._registry.ids:
                return self._registry.get(candidate)
        try:
            return self._registry.find(task)
        except Exception as exc:  # noqa: BLE001 - narrowed by class below
            from tidal_runtime.workflow_registry import AmbiguousWorkflow

            if isinstance(exc, AmbiguousWorkflow):
                LOGGER.info(
                    "workflow_route_ambiguous_legacy_fallback",
                    extra={"error": str(exc)},
                )
                return None
            raise

    def __len__(self) -> int:
        return len(self._registry)


@dataclass(frozen=True)
class RunnerWorkflowHost:
    catalog: ProductionWorkflowCatalog
    handlers: Mapping[str, Any]
    registry: Any


def load_runner_workflow_host(settings: Any = None) -> RunnerWorkflowHost | None:
    """Build the catalogue + step/domain handlers for the runner process.

    Returns ``None`` (and logs) when the agent-runtime workflow package or its
    definitions are not installed.  A definitions bundle that *is* present but
    invalid raises: a broken deployment must not silently lose workflow-aware
    trust classification.
    """

    try:
        from tidal_runtime.workflow_host import (
            WorkflowHostUnavailable,
            build_workflow_host,
        )
    except ImportError:
        LOGGER.warning("workflow_host_package_unavailable")
        return None
    root = getattr(settings, "workflow_root", "") or None
    try:
        host = build_workflow_host(root)
    except WorkflowHostUnavailable as exc:
        LOGGER.warning("workflow_definitions_unavailable", extra={"error": str(exc)})
        return None
    return RunnerWorkflowHost(
        catalog=ProductionWorkflowCatalog(host.registry),
        handlers=host.handlers,
        registry=host.registry,
    )


def declares_workflow(task: Any) -> bool:
    """Whether the submission explicitly selected a workflow definition."""

    params = getattr(task, "params", None) or {}
    if not isinstance(params, Mapping):
        return False
    return bool(params.get("workflow_id") or params.get("template"))


__all__ = [
    "ProductionWorkflowCatalog",
    "RunnerWorkflowHost",
    "declares_workflow",
    "load_runner_workflow_host",
]