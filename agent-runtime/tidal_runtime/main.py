"""agent-runtime entry point: task -> handler -> exit code (01a section 11)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from services.runner.workflow_engine import (
    WorkflowConfigurationError,
    WorkflowDrained,
    WorkflowFailed,
    WorkflowSuspended,
)
from tidal.workflow import WorkflowDef

from tidal_runtime import metrics
from tidal_runtime.clients.artifacts import ArtifactStore
from tidal_runtime.clients.audit import HttpAuditSink
from tidal_runtime.clients.checkpoints import CheckpointManager
from tidal_runtime.clients.heartbeat import HeartbeatLoop, HttpHeartbeatTransport
from tidal_runtime.clients.llm import LLMClient
from tidal_runtime.clients.mcp import MCPClient
from tidal_runtime.clients.objects import PresignObjectStore
from tidal_runtime.config import RuntimeSettings, read_task_token
from tidal_runtime.context import DrainSignal, TaskContext
from tidal_runtime.errors import (
    DrainRequested,
    FatalError,
    RetryableError,
    WatchdogTimeout,
)
from tidal_runtime.exit_codes import (
    EXIT_FATAL,
    EXIT_OK,
    EXIT_PREEMPTED,
    EXIT_RETRYABLE,
    EXIT_SUSPENDED,
    EXIT_TIMEOUT,
    status_to_exit,
)
from tidal_runtime.health import HealthServer, HealthState
from tidal_runtime.registry import get_handler, register_all
from tidal_runtime.step_handlers.http_adapters import adapters_from_env
from tidal_runtime.task import TaskSpec, TaskView, load_task_spec
from tidal_runtime.workflow_host import (
    WorkflowHost,
    WorkflowHostUnavailable,
    build_workflow_host,
)
from tidal_runtime.workflow_registry import UnknownWorkflow

logger = logging.getLogger("tidal_runtime")


def install_signal_handlers(drain: DrainSignal) -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, drain.request)
        except (NotImplementedError, RuntimeError, ValueError):
            # pragma: no cover - non-main thread fallback
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, lambda *_args: drain.request())


class Watchdog:
    """Local deadline guard: fire ``lead_s`` before activeDeadlineSeconds."""

    def __init__(
        self,
        started_at: datetime,
        active_deadline_s: int,
        lead_s: int = 30,
    ) -> None:
        self._started_at = started_at
        self._deadline = started_at + timedelta(
            seconds=max(0, active_deadline_s - lead_s)
        )

    def expired(self, now: datetime) -> bool:
        return now >= self._deadline


# Envelope keys live beside (not inside) the legacy handler contract.  The
# submit path persists them with the task for the distributor/engine; the
# single-handler path must strip them before HandlerParams(extra="forbid").
_LEGACY_ENVELOPE_KEYS = frozenset(
    {
        "workflow_id",
        "distribution",
        "context_refs",
        "mcp_tools",
        "adoption_distribution",
        "data_level",
        "clearance",
        "zone",
        "reviewer_uid",
        "batch_id",
        "batch_index",
        "batch_size",
        "parent_task_id",
        "document_preview",
        "preview",
        "subscription_id",
        # Control-plane snapshot of the pre-adaptation legacy params.
        "original_params",
    }
)


def legacy_handler_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return only the business keys a legacy handler's params model accepts."""

    return {
        str(key): value
        for key, value in params.items()
        if str(key) not in _LEGACY_ENVELOPE_KEYS
    }


async def execute_handler(
    spec: TaskSpec,
    handler: Any,
    ctx: TaskContext,
) -> int:
    """Validate params, run the handler and map every failure to an exit code."""

    try:
        params = handler.validate_params(legacy_handler_params(spec.params))
    except (PydanticValidationError, ValueError, FatalError) as exc:
        logger.error("params_invalid", extra={"error": str(exc)})
        return EXIT_FATAL
    started = time.monotonic()
    code = EXIT_FATAL
    try:
        result = await handler.run(ctx, params)
        code = status_to_exit(result.status)
    except DrainRequested as exc:
        logger.info("drain_at_boundary", extra={"step": exc.step})
        metrics.inc("runtime_drain_total", handler=spec.task_type.value)
        code = EXIT_PREEMPTED
    except WatchdogTimeout as exc:
        logger.error("runtime_timeout", extra={"step": exc.step})
        code = EXIT_TIMEOUT
    except RetryableError as exc:
        logger.error("retryable_failure", extra={"error": str(exc)})
        code = EXIT_RETRYABLE
    except FatalError as exc:
        logger.error("fatal_failure", extra={"error": str(exc)})
        code = EXIT_FATAL
    except Exception:  # noqa: BLE001 - unknown failures are conservatively fatal
        logger.exception("unhandled_exception")
        code = EXIT_FATAL
    metrics.observe(
        "runtime_handler_duration_seconds",
        time.monotonic() - started,
        handler=spec.task_type.value,
        status=str(code),
    )
    metrics.inc(
        "runtime_handler_total", handler=spec.task_type.value, status=str(code)
    )
    return code


def build_context(
    spec: TaskSpec, settings: RuntimeSettings, drain: DrainSignal
) -> tuple[TaskContext, HttpHeartbeatTransport]:
    token_provider = lambda: read_task_token(settings.token_path)  # noqa: E731
    root_uri = settings.checkpoint_root_uri(spec.tenant_id, spec.id)
    store = PresignObjectStore(
        settings.artifact_endpoint,
        task_id=spec.id,
        tenant_id=spec.tenant_id,
        bucket=settings.artifact_bucket,
        token_provider=token_provider,
        root_uri=root_uri,
    )
    artifacts = ArtifactStore(
        store,
        task_id=spec.id,
        tenant_id=spec.tenant_id,
        max_file_bytes=settings.max_artifact_bytes,
        max_total_bytes=settings.max_total_bytes,
    )
    llm = LLMClient(
        settings.model_gateway_url,
        token_provider,
        allowed_models=(spec.model_alias,),
    )
    mcp = MCPClient(
        settings.mcp_gateway_url,
        token_provider,
        allowed_tools=spec.allowed_mcp_tools or None,
    )
    audit_sink = (
        HttpAuditSink(
            settings.audit_endpoint or settings.artifact_endpoint,
            token_provider,
            task_id=spec.id,
        )
        if settings.audit_enabled
        else None
    )
    ctx = TaskContext(
        task=TaskView.from_spec(spec),
        llm=llm,
        mcp=mcp,
        artifacts=artifacts,
        checkpoints=CheckpointManager(store, spec.id),
        objects=store,
        drain=drain,
        sentinel_path=settings.drain_sentinel_path,
        workspace=Path(settings.workspace),
        started_at=datetime.now(UTC),
        audit=audit_sink,
    )
    transport = HttpHeartbeatTransport(settings.artifact_endpoint, token_provider)
    return ctx, transport


def load_workflow_host(
    settings: RuntimeSettings,
    *,
    token_provider: Callable[[], str | None] | None = None,
) -> WorkflowHost | None:
    """Load the 135-definition catalogue for this sandbox (fail fast if invalid).

    A runtime image without packaged definitions (legacy-only deployment) logs
    and stays on the legacy handler path.  A present-but-invalid bundle raises
    and aborts the task instead of silently degrading.
    """

    if not settings.workflow_enabled:
        logger.info("workflow_engine_disabled")
        return None
    notifier = None
    if token_provider is not None:
        notifier = adapters_from_env(token_provider).get("notifier")
    try:
        return build_workflow_host(
            settings.workflow_root or None,
            token_provider=token_provider,
            notifier=notifier,
        )
    except WorkflowHostUnavailable as exc:
        logger.warning("workflow_definitions_unavailable", extra={"error": str(exc)})
        return None


async def execute_workflow(
    spec: TaskSpec,
    workflow: WorkflowDef,
    host: WorkflowHost,
    ctx: TaskContext,
    settings: RuntimeSettings,
) -> int:
    """Run one DAG and map every terminal outcome to the frozen exit protocol."""

    started = time.monotonic()
    status = "fatal"
    try:
        run = await host.run(
            workflow,
            ctx.task,
            ctx,
            checkpoint_root_uri=settings.checkpoint_root_uri(
                spec.tenant_id, spec.id
            ),
        )
        status = "succeeded" if run.is_complete else "incomplete"
    except WorkflowDrained as exc:
        logger.info(
            "workflow_drained", extra={"step": exc.step_id, "workflow": workflow.id}
        )
        status = "drained"
        return EXIT_PREEMPTED
    except WorkflowSuspended as exc:
        # Approval gates suspend at a checkpointed boundary; exit 75 requeues
        # the task until a human decision is recorded (approval token bound to
        # the action + args hash).
        logger.info(
            "workflow_suspended", extra={"step": exc.step_id, "workflow": workflow.id}
        )
        status = "suspended"
        return EXIT_SUSPENDED
    except WorkflowFailed as exc:
        logger.error(
            "workflow_failed",
            extra={
                "workflow": workflow.id,
                "step": exc.step_id,
                "error": exc.error,
                "retryable": exc.retryable,
            },
        )
        status = "retryable" if exc.retryable else "failed"
        return EXIT_RETRYABLE if exc.retryable else EXIT_FATAL
    except WorkflowConfigurationError as exc:
        logger.error(
            "workflow_configuration_error",
            extra={"workflow": workflow.id, "error": str(exc)},
        )
        return EXIT_FATAL
    finally:
        metrics.observe(
            "runtime_workflow_duration_seconds",
            time.monotonic() - started,
            workflow=workflow.id,
            status=status,
        )
        metrics.inc(
            "runtime_workflow_total", workflow=workflow.id, status=status
        )
    logger.info(
        "workflow_completed",
        extra={"workflow": workflow.id, "steps": len(workflow.steps)},
    )
    return EXIT_OK


async def _watchdog_loop(
    ctx: TaskContext,
    watchdog: Watchdog,
    *,
    interval_s: float = 5.0,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    while True:
        if watchdog.expired(clock()):
            ctx.heartbeat.timed_out = True
            return
        await asyncio.sleep(interval_s)


def _route_workflow(
    host: WorkflowHost | None, spec: TaskSpec
) -> WorkflowDef | None:
    """Resolve the submitted workflow; an explicit unknown id is fatal."""

    if host is None:
        return None
    try:
        return host.find(spec)
    except UnknownWorkflow as exc:
        raise FatalError(f"unknown_workflow: {exc}") from exc


def _declares_workflow(spec: TaskSpec) -> bool:
    """Whether the submission explicitly selected a workflow definition."""

    params = spec.params if isinstance(spec.params, Mapping) else {}
    return bool(params.get("workflow_id") or params.get("template"))


async def run(settings: RuntimeSettings | None = None) -> int:
    settings = settings or RuntimeSettings()
    health_state = HealthState()
    health_server = HealthServer(
        health_state, metrics.render, settings.health_port
    )
    health_server.start()
    try:
        spec = load_task_spec(settings.task_spec_path)
        drain = DrainSignal()
        install_signal_handlers(drain)
        token_provider = lambda: read_task_token(settings.token_path)  # noqa: E731
        host = load_workflow_host(settings, token_provider=token_provider)
        workflow = _route_workflow(host, spec)
        if host is None and _declares_workflow(spec):
            # Never execute a named workflow through the legacy single handler:
            # a missing catalogue is a deployment error, not a silent downgrade.
            logger.error(
                "workflow_definitions_unavailable_for_named_workflow",
                extra={"task_id": spec.id, "params": sorted(spec.params)},
            )
            return EXIT_FATAL
        handler = None
        if workflow is None:
            # Legacy compatibility: only tasks the catalogue cannot route keep
            # the single-handler path.
            register_all()
            handler = get_handler(spec.task_type)
        ctx, transport = build_context(spec, settings, drain)
        watchdog = Watchdog(
            ctx.started_at,
            spec.active_deadline_s or settings.active_deadline_s,
            settings.watchdog_lead_s,
        )
        health_state.ready = True
        async with HeartbeatLoop(
            ctx, transport, interval_s=settings.heartbeat_interval_s
        ):
            watchdog_task = asyncio.create_task(
                _watchdog_loop(
                    ctx, watchdog, interval_s=settings.watchdog_interval_s
                )
            )
            try:
                if workflow is not None and host is not None:
                    return await execute_workflow(spec, workflow, host, ctx, settings)
                return await execute_handler(spec, handler, ctx)
            finally:
                watchdog_task.cancel()
    except FatalError as exc:
        logger.error("runtime_fatal", extra={"error": str(exc)})
        return EXIT_FATAL
    except Exception:  # noqa: BLE001 - startup failures are fatal
        logger.exception("runtime_startup_failed")
        return EXIT_FATAL
    finally:
        health_state.ready = False
        health_server.stop()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    )
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":  # pragma: no cover - process entry point
    main()