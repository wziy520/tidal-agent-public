"""Shared workflow engine executed inside the runner sandbox (spec 13 section 3).

One engine drives all 135 enterprise stories: Kahn topological ordering,
controlled parallelism for independent steps, per-step checkpoints, bounded
retries, drain at step boundaries (exit 75), resume, artifact collection,
distributor hand-off, notification and hash-chain audit.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from tidal.models import AuditEntry, Task
from tidal.workflow import (
    STEP_STATE_DONE,
    STEP_STATE_FAILED,
    STEP_STATE_PENDING,
    STEP_STATE_RUNNING,
    STEP_STATE_SKIPPED,
    TERMINAL_STEP_STATES,
    StepDef,
    StepResult,
    StepStatus,
    StepType,
    WorkflowDef,
    WorkflowRun,
)

EXIT_DRAINED = 75
CHECKPOINT_SCHEMA = "tidal.workflow.run.v1"
CHECKPOINT_LATEST_NAME = "checkpoint-latest.json"
CHECKPOINT_STEP_NAME = "checkpoint-{step:08d}.bin"


def _payload_digest(payload: Mapping[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "sha256"}
    return hashlib.sha256(_canonical_bytes(dict(body))).hexdigest()


class CheckpointStoreAdapter:
    """P2-11: two-stage, tenant-scoped, checksummed workflow checkpoints.

    Step blob first, then an atomically replaced ``latest`` pointer carrying
    the sha256 and the previous pointer.  Restore verifies the checksum and
    falls back to the previous step before restarting from scratch.
    """

    def __init__(
        self,
        store: Any,
        *,
        latest_uri_for: Callable[[str, str], str] | None = None,
    ) -> None:
        self._store = store
        self._latest_uri_for = latest_uri_for
        self._latest_cache: dict[tuple[str, str], str] = {}

    async def save(
        self, tenant_id: str, task_id: str, step: int, blob: bytes
    ) -> str:
        put_artifact = getattr(self._store, "put_artifact", None)
        if put_artifact is None:
            # Backward-compatible single-object store (tests, file store).
            return await self._store.put(task_id, step, blob)
        digest = hashlib.sha256(blob).hexdigest()
        step_uri = await put_artifact(
            tenant_id, task_id, CHECKPOINT_STEP_NAME.format(step=step), blob
        )
        previous = await self._read_pointer(tenant_id, task_id)
        pointer: dict[str, Any] = {
            "step": int(step),
            "uri": step_uri,
            "sha256": digest,
        }
        if previous is not None:
            pointer["previous"] = {
                key: previous[key]
                for key in ("step", "uri", "sha256")
                if key in previous
            }
        latest_uri = await put_artifact(
            tenant_id,
            task_id,
            CHECKPOINT_LATEST_NAME,
            _canonical_bytes(pointer),
        )
        self._latest_cache[(tenant_id, task_id)] = latest_uri
        return step_uri

    async def load(
        self, tenant_id: str, task_id: str, fallback_uri: str | None
    ) -> bytes | None:
        pointer = await self._read_pointer(tenant_id, task_id)
        for candidate in self._candidates(pointer):
            try:
                raw = await self._store.get(str(candidate["uri"]))
            except Exception:  # noqa: BLE001 - corrupt/missing => fall back
                continue
            expected = candidate.get("sha256")
            if expected and hashlib.sha256(raw).hexdigest() != expected:
                self._log_corruption(candidate)
                continue
            return raw
        if fallback_uri:
            try:
                return await self._store.get(fallback_uri)
            except Exception:  # noqa: BLE001 - unreadable => restart
                return None
        return None

    @staticmethod
    def _candidates(pointer: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
        candidates: list[Mapping[str, Any]] = []
        current: Mapping[str, Any] | None = pointer
        while current is not None and len(candidates) < 2:
            if "uri" in current:
                candidates.append(current)
            candidate = current.get("previous")
            current = candidate if isinstance(candidate, Mapping) else None
        return candidates

    async def _read_pointer(
        self, tenant_id: str, task_id: str
    ) -> Mapping[str, Any] | None:
        uri = self._latest_cache.get((tenant_id, task_id))
        if uri is None and self._latest_uri_for is not None:
            uri = self._latest_uri_for(tenant_id, task_id)
        if uri is None:
            return None
        try:
            raw = await self._store.get(uri)
            payload = json.loads(
                raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            )
        except Exception:  # noqa: BLE001 - no pointer yet
            return None
        return payload if isinstance(payload, Mapping) else None

    @staticmethod
    def _log_corruption(candidate: Mapping[str, Any]) -> None:
        logging.getLogger("tidal.workflow").warning(
            "workflow_checkpoint_sha_mismatch", extra={"uri": candidate.get("uri")}
        )


class WorkflowError(RuntimeError):
    """Base class for engine failures."""


class WorkflowConfigurationError(WorkflowError):
    """The definition cannot run (missing handler, bad wiring)."""


class WorkflowDrained(WorkflowError):
    """Drain observed at a step boundary; checkpoint saved (exit 75)."""

    exit_code = EXIT_DRAINED

    def __init__(self, run: WorkflowRun, step_id: str) -> None:
        self.run = run
        self.step_id = step_id
        super().__init__(f"workflow drained before step {step_id!r}")


class WorkflowFailed(WorkflowError):
    """A step exhausted its retries or failed fatally."""

    exit_code = 1

    def __init__(
        self,
        run: WorkflowRun,
        step_id: str,
        error: str,
        *,
        retryable: bool = False,
    ) -> None:
        self.run = run
        self.step_id = step_id
        self.error = error
        # Preserve the handler's retryable classification so the runtime can
        # exit 2 (retry) instead of 1 (fatal) after workflow retries are spent.
        self.retryable = retryable
        super().__init__(f"workflow failed at step {step_id!r}: {error}")


class WorkflowSuspended(WorkflowError):
    """An approval gate is waiting for a human decision."""

    def __init__(
        self, run: WorkflowRun, step_id: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        self.run = run
        self.step_id = step_id
        self.detail = dict(detail or {})
        super().__init__(f"workflow suspended at approval step {step_id!r}")


@runtime_checkable
class StepHandler(Protocol):
    """Plugin contract implemented by shared and domain handlers."""

    name: str

    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult: ...


@dataclass(frozen=True)
class WorkflowContext:
    """Runtime services visible to a step handler.

    Wraps (and reuses) the agent-runtime ``TaskContext`` services.  The engine
    supplies a fresh copy per wave with the immutable ``step_outputs`` snapshot
    so handlers never observe partially applied state.
    """

    task: Any
    llm: Any = None
    mcp: Any = None
    artifacts: Any = None
    checkpoints: Any = None
    objects: Any = None
    log: Any = field(default_factory=lambda: logging.getLogger("tidal.workflow"))
    params: Mapping[str, Any] = field(default_factory=dict)
    resolved_context: Mapping[str, Any] = field(default_factory=dict)
    step_outputs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    drain_check: Callable[[], bool] = field(default=lambda: False, repr=False)
    checkpoint_writer: Callable[[int, dict[str, Any]], Awaitable[str]] | None = field(
        default=None, repr=False
    )
    usage_recorder: Callable[..., None] | None = field(default=None, repr=False)
    notifier: Any = None
    #: Sandbox audit sink; step handlers (e.g. code_run) append evidence.
    audit: Any = None

    @classmethod
    def from_task_context(
        cls,
        ctx: Any,
        *,
        params: Mapping[str, Any] | None = None,
        resolved_context: Mapping[str, Any] | None = None,
        **overrides: Any,
    ) -> WorkflowContext:
        task = getattr(ctx, "task", None)
        task_params = getattr(task, "params", {}) or {}
        drain = getattr(ctx, "should_drain", None)
        writer = getattr(ctx, "checkpoint", None)
        usage = getattr(ctx, "record_usage", None)
        data: dict[str, Any] = {
            name: getattr(ctx, name, None)
            for name in (
                "llm",
                "mcp",
                "artifacts",
                "checkpoints",
                "objects",
                "log",
                "audit",
            )
        }
        data.update(
            {
                "task": task,
                "params": MappingProxyType(dict(params or task_params)),
                "resolved_context": MappingProxyType(dict(resolved_context or {})),
                "drain_check": drain or (lambda: False),
                "checkpoint_writer": writer,
                "usage_recorder": usage,
            }
        )
        data.update(overrides)
        return cls(**data)

    def should_drain(self) -> bool:
        try:
            return bool(self.drain_check())
        except Exception:  # pragma: no cover - defensive: never crash on a signal
            self.log.warning("workflow_drain_check_failed", exc_info=True)
            return False

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        if self.checkpoint_writer is None:
            return ""
        return await self.checkpoint_writer(step, dict(blob))

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        if self.usage_recorder is not None:
            self.usage_recorder(tokens, cpu_seconds)

    def with_step_outputs(
        self, outputs: Mapping[str, Mapping[str, Any]]
    ) -> WorkflowContext:
        snapshot = {
            step_id: MappingProxyType(dict(value))
            if isinstance(value, Mapping)
            else value
            for step_id, value in outputs.items()
        }
        return replace(self, step_outputs=MappingProxyType(snapshot))

    def with_workflow(
        self, workflow: WorkflowDef, outputs: Mapping[str, Mapping[str, Any]]
    ) -> WorkflowContext:
        """Bind workflow-level context refs (JIT references only) and outputs."""

        context_refs = [
            ref.model_dump(mode="json") for ref in workflow.context_refs
        ]
        params = dict(self.params)
        params.setdefault("context_refs", context_refs)
        resolved = dict(self.resolved_context)
        resolved.setdefault("context_refs", context_refs)
        return replace(
            self.with_step_outputs(outputs),
            params=MappingProxyType(params),
            resolved_context=MappingProxyType(resolved),
        )

    def resolve_inputs(self, step: StepDef) -> dict[str, Any]:
        """Resolve ``${param}`` and ``step.output`` references for domain handlers."""

        def resolve(value: Any) -> Any:
            if isinstance(value, str):
                if value.startswith("${") and value.endswith("}"):
                    key = value[2:-1].strip()
                    if key.startswith("params."):
                        key = key[len("params.") :]
                    for source in (
                        self.resolved_context,
                        self.params,
                        getattr(self.task, "params", None),
                    ):
                        if isinstance(source, Mapping) and key in source:
                            return source[key]
                    return value
                if "." in value:
                    step_id, _, path = value.partition(".")
                    if step_id in self.step_outputs:
                        current: Any = self.step_outputs[step_id]
                        for part in path.split("."):
                            if isinstance(current, Mapping) and part in current:
                                current = current[part]
                            else:
                                return value
                        return current
                return value
            if isinstance(value, Mapping):
                return {key: resolve(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [resolve(item) for item in value]
            return value

        return {
            key: resolve(value) for key, value in dict(step.inputs).items()
        }


def resolve_step_inputs(
    step: StepDef, outputs: Mapping[str, Mapping[str, Any]]
) -> StepDef:
    """Replace ``"sN.name"`` input references with completed step outputs."""

    def resolve(value: Any) -> Any:
        if isinstance(value, str):
            if value.startswith("${") or "." not in value:
                return value
            step_id, _, path = value.partition(".")
            if step_id not in outputs:
                return value
            current: Any = outputs[step_id]
            for part in path.split("."):
                if isinstance(current, Mapping) and part in current:
                    current = current[part]
                else:
                    return value
            return current
        if isinstance(value, Mapping):
            return {key: resolve(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [resolve(item) for item in value]
        return value

    return step.model_copy(update={"inputs": resolve(step.inputs)})


class WorkflowEngine:
    """Deterministic DAG executor shared by every workflow definition."""

    def __init__(
        self,
        handlers: Mapping[str, StepHandler],
        store: Any,
        *,
        distributor: Any = None,
        notifier: Any = None,
        audit: Any = None,
        clock: Callable[[], datetime] | None = None,
        max_parallel: int = 4,
        retry_backoff_s: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        checkpoint_latest_uri_for: Callable[[str, str], str] | None = None,
    ) -> None:
        if max_parallel < 1:
            raise WorkflowConfigurationError("max_parallel must be >= 1")
        if retry_backoff_s < 0:
            raise WorkflowConfigurationError("retry_backoff_s must be >= 0")
        self._handlers = MappingProxyType(self._expand_handlers(handlers))
        self._store = store
        self._checkpoints = (
            CheckpointStoreAdapter(store, latest_uri_for=checkpoint_latest_uri_for)
            if store is not None
            else None
        )
        self._distributor = distributor
        self._notifier = notifier
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_parallel = max_parallel
        self._retry_backoff_s = retry_backoff_s
        self._sleep = sleep or asyncio.sleep
        self._log = logging.getLogger("tidal.workflow")
        self._semaphore = asyncio.Semaphore(max_parallel)

    # -- public API -----------------------------------------------------
    async def run(
        self, workflow: WorkflowDef, task: Task, ctx: WorkflowContext
    ) -> WorkflowRun:
        self._validate_handlers(workflow)
        now = self._now()
        restored = await self._restore(workflow, task, now)
        if restored is None:
            run = WorkflowRun.initial(task.id, workflow, now)
            outputs: dict[str, Mapping[str, Any]] = {}
            await self._audit_event(task, "workflow.started", run, now)
        else:
            run, outputs = restored
            await self._audit_event(task, "workflow.resumed", run, now)

        order = workflow.topological_order()
        position = {step_id: index + 1 for index, step_id in enumerate(order)}
        steps = workflow.step_map

        while not run.is_complete:
            if ctx.should_drain():
                next_step = self._next_pending(run, order)
                run = await self._save(
                    workflow, task, run, outputs, position, next_step
                )
                now = self._now()
                run = run.with_current_step(next_step, now)
                await self._notify(task, "task.preempted", run, now)
                await self._audit_event(
                    task, "workflow.drained", run, now, step_id=next_step
                )
                raise WorkflowDrained(run, next_step or "")

            ready = self._ready_steps(run, steps, order)
            if not ready:
                pending = self._next_pending(run, order)
                error = "workflow blocked: no runnable step"
                run = run.with_current_step(pending, self._now())
                run = await self._save(
                    workflow, task, run, outputs, position, pending
                )
                await self._notify(task, "task.failed", run, self._now(), error)
                await self._audit_event(
                    task, "workflow.failed", run, self._now(), step_id=pending,
                    error=error,
                )
                raise WorkflowFailed(run, pending or "", error)

            bound = ctx.with_workflow(workflow, outputs)
            results = await asyncio.gather(
                *(self._run_step(step, bound) for step in ready)
            )
            failure: tuple[StepDef, StepResult] | None = None
            for step, result in zip(ready, results, strict=False):
                now = self._now()
                if result.status is StepStatus.SUCCEEDED:
                    outputs = {**outputs, step.id: dict(result.outputs)}
                    run = run.with_step_state(step.id, STEP_STATE_DONE, now)
                    run = run.with_current_step(None, now)
                    if result.artifacts:
                        run = run.with_artifacts(result.artifacts, now)
                    if step.checkpoint:
                        run = await self._save(
                            workflow, task, run, outputs, position, step.id
                        )
                    await self._audit_event(
                        task,
                        "workflow.step.completed",
                        run,
                        now,
                        step_id=step.id,
                        payload={"outputs": sorted(result.outputs)},
                    )
                elif result.status is StepStatus.SKIPPED:
                    run = run.with_step_state(step.id, STEP_STATE_SKIPPED, now)
                    run = run.with_current_step(None, now)
                    if step.checkpoint:
                        run = await self._save(
                            workflow, task, run, outputs, position, step.id
                        )
                    await self._audit_event(
                        task, "workflow.step.skipped", run, now, step_id=step.id
                    )
                elif result.status is StepStatus.PREEMPTED:
                    run = await self._save(
                        workflow, task, run, outputs, position, step.id
                    )
                    now = self._now()
                    run = run.with_current_step(step.id, now)
                    await self._notify(task, "task.preempted", run, now)
                    await self._audit_event(
                        task, "workflow.drained", run, now, step_id=step.id
                    )
                    raise WorkflowDrained(run, step.id)
                elif result.status is StepStatus.SUSPENDED:
                    run = await self._save(
                        workflow, task, run, outputs, position, step.id
                    )
                    now = self._now()
                    run = run.with_current_step(step.id, now)
                    await self._notify(
                        task, "approval.required", run, now, result.error
                    )
                    await self._audit_event(
                        task,
                        "workflow.suspended",
                        run,
                        now,
                        step_id=step.id,
                        payload=dict(result.detail),
                    )
                    raise WorkflowSuspended(run, step.id, result.detail)
                else:
                    run = run.with_step_state(step.id, STEP_STATE_FAILED, now)
                    run = await self._save(
                        workflow, task, run, outputs, position, step.id
                    )
                    failure = (step, result)
                    break

            if failure is not None:
                step, result = failure
                now = self._now()
                run = self._skip_remaining(run, order, now)
                run = await self._save(
                    workflow, task, run, outputs, position, step.id
                )
                await self._notify(task, "task.failed", run, now, result.error)
                await self._audit_event(
                    task,
                    "workflow.failed",
                    run,
                    now,
                    step_id=step.id,
                    error=result.error,
                    payload={"status": result.status.value},
                )
                raise WorkflowFailed(
                    run,
                    step.id,
                    result.error or "step failed",
                    retryable=result.status is StepStatus.RETRYABLE,
                )

        run = await self._save(
            workflow, task, run, outputs, position, None
        )
        run = await self._distribute(workflow, task, run)
        now = self._now()
        await self._notify(task, "task.succeeded", run, now)
        await self._audit_event(task, "workflow.completed", run, now)
        return run

    # -- step execution -------------------------------------------------
    async def _run_step(self, step: StepDef, ctx: WorkflowContext) -> StepResult:
        handler = self._resolve_handler(step)
        resolved = resolve_step_inputs(step, ctx.step_outputs)
        attempt = 0
        while True:
            if ctx.should_drain():
                return StepResult.preempted(reason="drain")
            async with self._semaphore:
                try:
                    result = await handler.execute(resolved, ctx)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - classified below
                    ctx.log.exception("workflow_step_error", extra={"step": step.id})
                    result = _classify_exception(exc)
            if result.tokens_used or result.cpu_seconds:
                ctx.record_usage(result.tokens_used, result.cpu_seconds)
            if result.status is StepStatus.RETRYABLE and attempt < step.retry:
                attempt += 1
                delay = self._retry_backoff_s * (2 ** (attempt - 1))
                if delay > 0:
                    await self._sleep(delay)
                continue
            return result.model_copy(
                update={"detail": {**result.detail, "attempts": attempt + 1}}
            )

    def _resolve_handler(self, step: StepDef) -> StepHandler:
        candidates: list[str] = []
        if step.type is StepType.DOMAIN:
            candidates.append(_strip_prefix(step.uses or ""))
        else:
            if step.uses:
                candidates.append(_strip_prefix(step.uses))
            candidates.append(step.type.value)
        for name in candidates:
            handler = self._handlers.get(name)
            if handler is not None:
                return _HandlerAdapter(handler)
        raise WorkflowConfigurationError(
            f"no handler registered for step {step.id!r} "
            f"(looked up {', '.join(candidates)})"
        )

    def _validate_handlers(self, workflow: WorkflowDef) -> None:
        for step in workflow.steps:
            self._resolve_handler(step)

    # -- checkpointing / resume ----------------------------------------
    async def _save(
        self,
        workflow: WorkflowDef,
        task: Task,
        run: WorkflowRun,
        outputs: Mapping[str, Mapping[str, Any]],
        position: Mapping[str, int],
        step_id: str | None,
    ) -> WorkflowRun:
        if self._checkpoints is None:
            return run
        step_number = position.get(step_id or "", len(position))
        payload = {
            "schema": CHECKPOINT_SCHEMA,
            "workflow_id": workflow.id,
            "workflow_version": workflow.version,
            "params_hash": _params_hash(task.params),
            "run": run.model_dump(mode="json"),
            "outputs": dict(outputs),
        }
        payload["sha256"] = _payload_digest(payload)
        uri = await self._checkpoints.save(
            str(getattr(task, "tenant_id", "") or ""),
            task.id,
            int(step_number),
            _canonical_bytes(payload),
        )
        return run.with_checkpoint_uri(uri, self._now())

    async def _restore(
        self, workflow: WorkflowDef, task: Task, now: datetime
    ) -> tuple[WorkflowRun, dict[str, Mapping[str, Any]]] | None:
        uri = getattr(task, "checkpoint_uri", None)
        if self._checkpoints is None:
            return None
        try:
            raw = await self._checkpoints.load(
                str(getattr(task, "tenant_id", "") or ""), task.id, uri
            )
            if raw is None:
                return None
            payload = json.loads(
                raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            )
        except Exception:  # noqa: BLE001 - corrupt checkpoint => restart cleanly
            self._log.warning("workflow_checkpoint_unreadable", exc_info=True)
            return None
        if not isinstance(payload, Mapping):
            return None
        digest = payload.get("sha256")
        if digest is not None and digest != _payload_digest(payload):
            self._log.warning("workflow_checkpoint_sha_mismatch")
            return None
        if payload.get("workflow_id") != workflow.id:
            return None
        if int(payload.get("workflow_version", 0)) != workflow.version:
            return None
        if payload.get("params_hash") != _params_hash(task.params):
            return None
        try:
            run = WorkflowRun.model_validate(payload["run"])
        except Exception:  # noqa: BLE001 - incompatible snapshot => restart
            self._log.warning("workflow_checkpoint_invalid", exc_info=True)
            return None
        valid_ids = {step.id for step in workflow.steps}
        if set(run.step_states) != valid_ids:
            return None
        states = {
            step_id: (
                STEP_STATE_PENDING if state == STEP_STATE_RUNNING else state
            )
            for step_id, state in run.step_states.items()
        }
        run = run.model_copy(
            update={
                "step_states": states,
                "current_step": None,
                "checkpoint_uri": uri,
                "updated_at": now,
            }
        )
        raw_outputs = payload.get("outputs") or {}
        outputs: dict[str, Mapping[str, Any]] = {}
        if isinstance(raw_outputs, Mapping):
            for step_id, value in raw_outputs.items():
                if isinstance(value, Mapping):
                    outputs[str(step_id)] = dict(value)
        return run, outputs

    # -- distribution / notify / audit ---------------------------------
    async def _distribute(
        self, workflow: WorkflowDef, task: Task, run: WorkflowRun
    ) -> WorkflowRun:
        if self._distributor is None or not workflow.distribution:
            return run
        distribution_task = _task_with_distribution(task, workflow)
        try:
            records = await self._distributor.plan(distribution_task)
        except Exception as exc:  # noqa: BLE001 - distribution is post-success
            self._log.warning("workflow_distribution_plan_failed", exc_info=True)
            await self._audit_event(
                task, "workflow.distribution.failed", run, self._now(),
                error=str(exc),
            )
            return run
        artifacts: dict[str, str] = {}
        for record in records:
            try:
                outcome = await self._distributor.execute(record.id)
            except Exception as exc:  # noqa: BLE001 - record and continue
                self._log.warning(
                    "workflow_distribution_failed",
                    extra={"record_id": record.id},
                    exc_info=True,
                )
                artifacts[f"distribution:{record.id}"] = "failed"
                await self._audit_event(
                    task,
                    "workflow.distribution.failed",
                    run,
                    self._now(),
                    payload={"record_id": record.id, "error": str(exc)},
                )
                continue
            artifacts[f"distribution:{record.id}"] = (
                getattr(outcome, "result_ref", None)
                or getattr(outcome, "state", "delivered")
            )
            await self._audit_event(
                task,
                "workflow.distribution.completed",
                run,
                self._now(),
                payload={"record_id": record.id},
            )
        return run.with_artifacts(artifacts, self._now()) if artifacts else run

    async def _notify(
        self,
        task: Task,
        event: str,
        run: WorkflowRun,
        now: datetime,
        error: str | None = None,
    ) -> None:
        if self._notifier is None:
            return
        uid = getattr(task, "owner_uid", None) or (
            (getattr(task, "params", {}) or {}).get("owner_uid")
        )
        if not uid:
            return
        payload = {
            "task_id": task.id,
            "workflow_id": run.workflow_id,
            "state": event,
            "current_step": run.current_step,
            "error": error,
        }
        try:
            await self._notifier.notify(uid, event, payload)
        except Exception:  # noqa: BLE001 - notification must not mask results
            self._log.warning("workflow_notify_failed", exc_info=True)

    async def _audit_event(
        self,
        task: Task,
        action: str,
        run: WorkflowRun,
        now: datetime,
        *,
        step_id: str | None = None,
        error: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        if self._audit is None:
            return
        uid = getattr(task, "owner_uid", None)
        entry = AuditEntry(
            entry_id=uuid.uuid4().hex,
            tenant_id=getattr(task, "tenant_id", None),
            actor=f"task:{uid}" if uid else "workflow-engine",
            action=action,
            target=task.id,
            payload={
                "workflow_id": run.workflow_id,
                "step_id": step_id,
                "checkpoint_uri": run.checkpoint_uri,
                "error": error,
                **dict(payload or {}),
            },
            ts=now,
        )
        try:
            await self._audit.append(entry)
        except Exception:  # noqa: BLE001 - audit outage must not mask results
            self._log.warning("workflow_audit_failed", exc_info=True)

    # -- helpers --------------------------------------------------------
    def _now(self) -> datetime:
        return self._clock()

    @staticmethod
    def _expand_handlers(
        handlers: Mapping[str, StepHandler],
    ) -> dict[str, StepHandler]:
        expanded: dict[str, StepHandler] = {}
        for key, handler in handlers.items():
            expanded[key] = handler
            expanded.setdefault(_strip_prefix(key), handler)
            name = getattr(handler, "name", None)
            if isinstance(name, str) and name:
                expanded.setdefault(_strip_prefix(name), handler)
        return expanded

    @staticmethod
    def _ready_steps(
        run: WorkflowRun,
        steps: Mapping[str, StepDef],
        order: list[str],
    ) -> list[StepDef]:
        return [
            steps[step_id]
            for step_id in order
            if run.step_states.get(step_id) == STEP_STATE_PENDING
            and all(
                run.step_states.get(dependency) in TERMINAL_STEP_STATES
                for dependency in steps[step_id].depends_on
            )
        ]

    @staticmethod
    def _next_pending(run: WorkflowRun, order: list[str]) -> str | None:
        for step_id in order:
            if run.step_states.get(step_id) in {
                STEP_STATE_PENDING,
                STEP_STATE_RUNNING,
            }:
                return step_id
        return None

    @staticmethod
    def _skip_remaining(
        run: WorkflowRun, order: list[str], now: datetime
    ) -> WorkflowRun:
        updated = run
        for step_id in order:
            state = updated.step_states.get(step_id)
            if state in {STEP_STATE_PENDING, STEP_STATE_RUNNING}:
                updated = updated.with_step_state(step_id, STEP_STATE_SKIPPED, now)
        return updated


@runtime_checkable
class WorkflowCatalog(Protocol):
    """Routing seam implemented by the runtime workflow registry."""

    def find(self, task: Any) -> WorkflowDef | None: ...


class WorkflowRunner:
    """Runner integration seam: ADMITTED task -> WorkflowDef -> engine.run."""

    def __init__(
        self,
        catalog: WorkflowCatalog,
        engine: WorkflowEngine,
        *,
        context_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self._catalog = catalog
        self._engine = engine
        self._context_factory = context_factory

    async def on_admitted(
        self, task: Any, ctx: WorkflowContext | None = None
    ) -> WorkflowRun | None:
        workflow = self._catalog.find(task)
        if workflow is None:
            return None
        if ctx is None:
            if self._context_factory is None:
                raise WorkflowConfigurationError(
                    "workflow context is not configured"
                )
            ctx = self._context_factory(task)
            if inspect.isawaitable(ctx):
                ctx = await ctx
        return await self._engine.run(workflow, task, ctx)


def _strip_prefix(value: str) -> str:
    for prefix in ("common.", "domain."):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


@dataclass(frozen=True)
class _StepView:
    """Step snapshot shaped by a domain plugin's own frozen StepDef class."""

    id: str
    type: Any
    uses: str | None
    inputs: dict[str, Any]
    outputs: list[str]
    retry: int
    checkpoint: bool
    depends_on: list[str]
    fan_out: str | None
    args: dict[str, Any]
    description: str | None


class _HandlerAdapter:
    """Normalises third-party domain plugins onto the shared handler contract."""

    def __init__(self, handler: StepHandler) -> None:
        self._handler = handler
        self.name = getattr(handler, "name", "")

    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult:
        raw = await self._handler.execute(_adapt_step(step, self._handler), ctx)
        return _coerce_step_result(raw)


def _expected_domain_type(handler: Any) -> Any:
    for cls in type(handler).__mro__:
        module = sys.modules.get(cls.__module__)
        candidate = getattr(module, "StepType", None)
        domain = getattr(candidate, "DOMAIN", None)
        if domain is not None:
            return domain
    return None


def _adapt_step(step: StepDef, handler: Any) -> Any:
    if step.type is not StepType.DOMAIN:
        return step
    expected = _expected_domain_type(handler)
    if expected is None or step.type is expected:
        return step
    return _StepView(
        id=step.id,
        type=expected,
        uses=step.uses,
        inputs=dict(step.inputs),
        outputs=list(step.outputs),
        retry=step.retry,
        checkpoint=step.checkpoint,
        depends_on=list(step.depends_on),
        fan_out=step.fan_out,
        args=dict(step.args),
        description=step.description,
    )


_STATUS_ALIASES = {
    "success": StepStatus.SUCCEEDED,
    "ok": StepStatus.SUCCEEDED,
    "failed": StepStatus.FATAL,
    "failure": StepStatus.FATAL,
    "error": StepStatus.FATAL,
    "skipped": StepStatus.SKIPPED,
}


def _coerce_step_result(raw: Any) -> StepResult:
    if isinstance(raw, StepResult):
        return raw
    if isinstance(raw, Mapping):
        return StepResult.ok(outputs=raw)
    try:
        status_raw = getattr(raw, "status", StepStatus.FATAL)
        status = (
            status_raw
            if isinstance(status_raw, StepStatus)
            else StepStatus(str(status_raw))
        )
    except ValueError:
        status = _STATUS_ALIASES.get(
            str(getattr(raw, "status", "")).lower(), StepStatus.FATAL
        )
    detail: dict[str, Any] = {}
    for key in ("detail", "summary", "metrics"):
        value = getattr(raw, key, None)
        if isinstance(value, Mapping):
            detail.update(value)
    return StepResult(
        status=status,
        outputs=dict(getattr(raw, "outputs", {}) or {}),
        artifacts=_coerce_artifacts(getattr(raw, "artifacts", None)),
        tokens_used=max(0, _safe_int(getattr(raw, "tokens_used", 0))),
        cpu_seconds=max(0.0, _safe_float(getattr(raw, "cpu_seconds", 0.0))),
        error=getattr(raw, "error", None),
        detail=detail,
    )


def _coerce_artifacts(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {str(key): str(uri) for key, uri in value.items()}
    artifacts: dict[str, str] = {}
    for item in value:
        if isinstance(item, str):
            artifacts[item] = item
        elif isinstance(item, Mapping):
            name = item.get("name")
            if name:
                artifacts[str(name)] = str(item.get("uri") or "")
        else:
            name = getattr(item, "name", None)
            if name:
                artifacts[str(name)] = str(getattr(item, "uri", "") or "")
    return artifacts


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _classify_exception(exc: Exception) -> StepResult:
    retryable = (
        bool(getattr(exc, "retryable", False))
        or isinstance(exc, TimeoutError)
        or exc.__class__.__name__ in {"RetryableError", "TimeoutError"}
        or getattr(exc, "code", "") in {"retryable", "timeout", "upstream_error"}
    )
    if retryable:
        return StepResult.retryable(str(exc))
    return StepResult.fatal(str(exc))


def _params_hash(params: Mapping[str, Any]) -> str:
    material = json.dumps(
        dict(params or {}),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _task_with_distribution(task: Task, workflow: WorkflowDef) -> Task:
    params = dict(getattr(task, "params", {}) or {})
    if not params.get("distribution"):
        params["distribution"] = [
            target.model_dump(mode="json") for target in workflow.distribution
        ]
    model_copy = getattr(task, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"params": params})
    return task  # pragma: no cover - TaskView-like fallback