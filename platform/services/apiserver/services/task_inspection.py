"""Read-only task inspection: events, logs, artifacts and signed URLs.

The control plane already records state transitions in the hash-chained audit
log and (for scheduler/runner flows) in the task event sink.  This service
composes the console timeline from the audit trail plus the immutable
timestamps stored on the task row, so the endpoint works without any new
storage primitive.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.artifact_urls import presign_artifact_uri
from services.apiserver.services.audit_service import fetch_audit_entries
from services.apiserver.services.task_service import TaskService
from services.apiserver.settings import APISettings
from tidal.clearance import can_view_review, effective_clearance
from tidal.errors import NotFound, ValidationError
from tidal.models import Task, TaskEvent
from tidal.statemachine import TaskState

_TERMINAL = {
    TaskState.SUCCEEDED,
    TaskState.FAILED,
    TaskState.CANCELLED,
    TaskState.EXPIRED,
}
_STATE_ORDER: dict[TaskState, int] = {state: index for index, state in enumerate(TaskState)}


def _event(
    task_id: str,
    from_state: TaskState,
    to_state: TaskState,
    ts: datetime,
    reason: str = "",
    actor: str = "system",
) -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        from_state=from_state,
        to_state=to_state,
        ts=ts,
        reason=reason,
        actor=actor,
    )


def _audit_transition(entry: Any) -> TaskEvent | None:
    action = str(entry.action)
    payload = entry.payload or {}
    from_raw = payload.get("from_state")
    try:
        from_state = TaskState(str(from_raw)) if from_raw else TaskState.QUEUED
    except ValueError:
        return None
    if action == "task.submitted":
        return _event(
            str(payload.get("task_id") or entry.resource_id or ""),
            TaskState.DRAFT,
            TaskState.QUEUED,
            entry.ts,
            reason="submitted",
            actor=entry.actor,
        )
    if action == "task.cancelled":
        return _event(
            str(payload.get("task_id") or entry.resource_id or ""),
            from_state,
            TaskState.CANCELLED,
            entry.ts,
            reason=str(payload.get("reason") or "cancelled"),
            actor=entry.actor,
        )
    return None


def _synthetic_events(task: Task, covered: set[tuple[TaskState, TaskState]]) -> list[TaskEvent]:
    events: list[TaskEvent] = []
    queued_at = task.queued_at or (None if task.state is TaskState.DRAFT else task.created_at)
    if queued_at is not None and (TaskState.DRAFT, TaskState.QUEUED) not in covered:
        events.append(
            _event(task.id, TaskState.DRAFT, TaskState.QUEUED, queued_at, "submitted")
        )
    if task.started_at is not None:
        for pair in (
            (TaskState.QUEUED, TaskState.ADMITTED),
            (TaskState.ADMITTED, TaskState.RUNNING),
        ):
            if pair not in covered:
                events.append(_event(task.id, pair[0], pair[1], task.started_at, "scheduled"))
    if task.checkpoint_step > 0 and task.updated_at is not None:
        pair = (TaskState.RUNNING, TaskState.CHECKPOINTED)
        if pair not in covered:
            events.append(
                _event(
                    task.id,
                    TaskState.RUNNING,
                    TaskState.CHECKPOINTED,
                    task.updated_at,
                    "checkpoint saved",
                    actor="system:runner",
                )
            )
    if task.state in _TERMINAL and task.finished_at is not None:
        previous = (
            TaskState.RUNNING
            if task.started_at is not None
            else TaskState.QUEUED
        )
        pair = (previous, task.state)
        if pair not in covered:
            events.append(
                _event(
                    task.id,
                    previous,
                    task.state,
                    task.finished_at,
                    task.error or task.state.value.lower(),
                    actor="system:runner",
                )
            )
    return events


class TaskInspectionService:
    def __init__(
        self,
        repos: RepoBundle,
        settings: APISettings,
        tasks: TaskService,
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._tasks = tasks

    async def _authorized_task(
        self, principal: Principal, tenant_id: str | None, task_id: str
    ) -> Task:
        """Owner/admin read plus the assigned reviewer of a high-clearance task.

        L3/L4 decisions belong to the independent reviewer, so the reviewer
        must be able to inspect the facts/artifacts that justify the decision.
        The owner/admin path stays the task service's authority; the fallback
        is limited to the same tenant and to ``can_view_review`` (owner or the
        assigned reviewer), never a broader tenant-wide read.
        """

        try:
            return await self._tasks.authorized_task(
                principal, tenant_id, task_id
            )
        except NotFound:
            task = await self._repos.tasks.get(task_id)
            if task is None:
                raise NotFound("task not found") from None
            if task.tenant_id != tenant_id and principal.role != "platform-admin":
                raise NotFound("task not found") from None
            if not can_view_review(
                clearance=effective_clearance(
                    clearance=task.clearance,
                    data_level=task.data_level.value,
                ),
                owner_uid=task.owner_uid,
                reviewer_uid=task.reviewer_uid,
                actor_uid=principal.uid,
            ):
                raise NotFound("task not found") from None
            return task

    async def events(
        self, *, principal: Principal, tenant_id: str | None, task_id: str
    ) -> list[TaskEvent]:
        task = await self._authorized_task(principal, tenant_id, task_id)
        entries = await fetch_audit_entries(self._repos, task.tenant_id)
        events: list[TaskEvent] = []
        covered: set[tuple[TaskState, TaskState]] = set()
        for entry in entries:
            payload = entry.payload or {}
            resource_type = payload.get("resource_type") or entry.target.partition(":")[0]
            resource_id = payload.get("resource_id") or (
                entry.target.partition(":")[2] or None
            )
            if resource_type != "task" or resource_id != task.id:
                continue
            mapped = _audit_transition(entry)
            if mapped is None or mapped.task_id != task.id:
                continue
            events.append(mapped)
            covered.add((mapped.from_state, mapped.to_state))
        events.extend(_synthetic_events(task, covered))
        events.sort(key=lambda item: (item.ts, _STATE_ORDER.get(item.to_state, 0)))
        return events

    async def logs(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        task_id: str,
        tail: int,
    ) -> dict[str, Any]:
        task = await self._authorized_task(principal, tenant_id, task_id)
        lines = await self._log_lines(task)
        truncated = len(lines) > tail
        selected = lines[-tail:] if truncated else lines
        return {
            "lines": selected,
            "truncated": truncated,
            "cursor": str(len(lines)),
        }

    async def log_text(
        self, *, principal: Principal, tenant_id: str | None, task_id: str
    ) -> str:
        task = await self._authorized_task(principal, tenant_id, task_id)
        return "\n".join(await self._log_lines(task))

    async def _log_lines(self, task: Task) -> list[str]:
        key = f"{self._settings.task_log_cache_prefix}{task.id}"
        try:
            cached = await self._repos.cache.get_json(key)
        except Exception:  # noqa: BLE001 - cache outage degrades to metadata logs
            cached = None
        if isinstance(cached, dict):
            raw = cached.get("lines")
            if isinstance(raw, list) and all(isinstance(line, str) for line in raw):
                return list(raw)
        return _lifecycle_lines(task)

    async def artifacts(
        self, *, principal: Principal, tenant_id: str | None, task_id: str
    ) -> dict[str, Any]:
        task = await self._authorized_task(principal, tenant_id, task_id)
        key = f"{self._settings.task_artifact_cache_prefix}{task.id}"
        try:
            cached = await self._repos.cache.get_json(key)
        except Exception:  # noqa: BLE001 - artifact cache is optional
            cached = None
        artifacts: list[dict[str, Any]] = []
        manifest: dict[str, Any] | None = None
        if isinstance(cached, dict):
            raw_manifest = cached.get("manifest")
            manifest = raw_manifest if isinstance(raw_manifest, dict) else None
            raw_items = cached.get("artifacts")
            if isinstance(raw_items, list):
                artifacts = [item for item in raw_items if isinstance(item, dict)]
        if not artifacts and task.result_uri:
            name = task.result_uri.rstrip("/").rsplit("/", 1)[-1]
            artifacts = [
                {
                    "name": name or "result",
                    "path": name or "result",
                    "kind": "file",
                    "size": 0,
                    "sha256": "",
                }
            ]
            manifest = {"version": "v1", "generated_at": task.updated_at.isoformat()}
        return {
            "manifest": manifest,
            "artifacts": artifacts,
            "result_uri": task.result_uri,
        }

    async def sign(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        task_id: str,
        path: str,
    ) -> dict[str, Any]:
        if not path or ".." in path.replace("\\", "/").split("/"):
            raise ValidationError("artifact path is invalid")
        listing = await self.artifacts(
            principal=principal, tenant_id=tenant_id, task_id=task_id
        )
        task = await self._authorized_task(principal, tenant_id, task_id)
        known = {
            str(item.get("path"))
            for item in listing["artifacts"]
            if item.get("path")
        }
        if path not in known:
            raise NotFound("artifact not found")
        base = task.result_uri
        if not base:
            raise NotFound("artifact has no downloadable location")
        url = (
            base
            if base.rstrip("/").endswith(path)
            else f"{base.rstrip('/')}/{path.lstrip('/')}"
        )
        presigned = presign_artifact_uri(
            url,
            tenant_id=task.tenant_id,
            endpoint=self._settings.s3_endpoint,
            bucket=self._settings.s3_bucket,
            access_key=self._settings.s3_access_key,
            secret_key=self._settings.s3_secret_key,
            region=self._settings.s3_region,
            ttl_s=self._settings.artifact_presign_ttl_s,
            now=self._repos.clock(),
        )
        # Explicit degradation: without object-store credentials the raw
        # s3:// URI is still returned so the console can show/copy it.
        return {"url": presigned or url, "presigned": presigned is not None}


def _lifecycle_lines(task: Task) -> list[str]:
    rows: list[tuple[datetime | None, str]] = [
        (task.created_at, f"task {task.id} created state={task.state.value}")
    ]
    if task.queued_at is not None:
        rows.append((task.queued_at, "task queued, waiting for a tidal window"))
    if task.started_at is not None:
        rows.append((task.started_at, "sandbox admitted and job started"))
    if task.checkpoint_step > 0:
        rows.append(
            (
                task.updated_at,
                f"checkpoint saved step={task.checkpoint_step}",
            )
        )
    if task.finished_at is not None:
        rows.append((task.finished_at, f"task finished state={task.state.value}"))
    if task.error:
        rows.append((task.finished_at or task.updated_at, f"error: {task.error}"))
    rows.sort(key=lambda item: item[0] or task.created_at)
    return [
        f"[{(ts or task.created_at).astimezone(UTC).isoformat()}] {message}"
        for ts, message in rows
    ]