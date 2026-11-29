"""Task query and cancellation orchestration (US-002/US-003)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from services.apiserver.auth.jwt import Principal
from services.apiserver.metrics import ApiMetrics
from services.apiserver.repository.protocols import OutboxEvent, RepoBundle
from services.apiserver.schemas.tasks import TaskRead, task_to_read
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.quota_service import QuotaService
from services.apiserver.services.task_queries import fetch_all_tasks
from services.apiserver.services.task_submit import SubmitResult, TaskSubmitter
from services.apiserver.services.template_service import TemplateService
from services.apiserver.settings import APISettings
from tidal.errors import NotFound
from tidal.models import Task
from tidal.statemachine import TaskState

__all__ = ["CancelResult", "SubmitResult", "TaskService", "fetch_all_tasks"]


@dataclass(frozen=True)
class CancelResult:
    task: Task
    already_cancelled: bool


class TaskService:
    def __init__(
        self,
        repos: RepoBundle,
        settings: APISettings,
        audit: AuditService,
        quota: QuotaService,
        templates: TemplateService,
        metrics: ApiMetrics | None = None,
        distribution_guard=None,
        notification_service=None,
        mcp_guard=None,
        org_quota=None,
        policy_data=None,
        org_directory=None,
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._audit = audit
        self._notifications = notification_service
        self._submitter = TaskSubmitter(
            repos,
            settings,
            audit,
            quota,
            templates,
            metrics,
            distribution_guard,
            mcp_guard,
            org_quota,
            policy_data,
            org_directory=org_directory,
        )

    async def submit(self, **kwargs) -> SubmitResult:
        result = await self._submitter.submit(**kwargs)
        if not result.replayed:
            await self._notify(result.task, "task.queued")
        return result

    async def _notify(self, task: Task, event: str) -> None:
        if self._notifications is None:
            return
        await self._notifications.notify_task_state(task, event)

    async def list_tasks(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
        task_type=None,
        created_after: datetime | None = None,
        q: str | None = None,
    ) -> tuple[list[TaskRead], int]:
        tasks = await fetch_all_tasks(self._repos, tenant_id, state)
        if principal.role == "employee":
            tasks = [task for task in tasks if task.owner_uid == principal.uid]
        if task_type is not None:
            tasks = [task for task in tasks if task.task_type == task_type]
        if created_after is not None:
            tasks = [task for task in tasks if task.created_at >= created_after]
        keyword = (q or "").strip().lower()
        if keyword:
            tasks = [
                task
                for task in tasks
                if keyword in task.title.lower()
                or keyword in str(task.params).lower()
            ]
        tasks.sort(key=lambda task: (-task.created_at.timestamp(), task.id))
        total = len(tasks)
        page_items = tasks[(page - 1) * limit : page * limit]
        rows = []
        for task in page_items:
            position = (
                await self._repos.queue.position(task.id)
                if task.state is TaskState.QUEUED
                else None
            )
            rows.append(task_to_read(task, position or None))
        return rows, total

    async def get_task(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        task_id: str,
    ) -> TaskRead:
        task = await self._authorized_task(principal, tenant_id, task_id)
        position = (
            await self._repos.queue.position(task.id)
            if task.state is TaskState.QUEUED
            else None
        )
        return task_to_read(task, position or None)

    async def queue_position(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        task_id: str,
    ) -> dict:
        task = await self._authorized_task(principal, tenant_id, task_id)
        position = (
            await self._repos.queue.position(task.id)
            if task.state is TaskState.QUEUED
            else 0
        )
        return {
            "task_id": task.id,
            "state": task.state.value,
            "position": position,
            "global_position": position,
            "estimated_window_start": await self._estimated_window_start(
                task, position
            ),
        }

    async def _estimated_window_start(
        self, task: Task, position: int
    ) -> datetime:
        if task.state is not TaskState.QUEUED:
            return task.started_at or self._repos.clock()
        try:
            snapshot = await self._repos.cache.get_json(
                self._settings.status_cache_key
            )
        except Exception:  # noqa: BLE001 - cache outage falls back to now
            snapshot = None
        if isinstance(snapshot, dict) and snapshot.get("window_open") is not True:
            next_transition = snapshot.get("next_transition")
            if isinstance(next_transition, str):
                try:
                    parsed = datetime.fromisoformat(
                        next_transition.replace("Z", "+00:00")
                    )
                    if parsed.tzinfo is not None:
                        return parsed
                except ValueError:
                    pass
        return self._repos.clock()

    async def cancel(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        task_id: str,
        reason: str = "",
        request_id: str = "",
        idempotent: bool = False,
    ) -> CancelResult:
        task = await self._authorized_task(principal, tenant_id, task_id)
        if idempotent and task.state is TaskState.CANCELLED:
            return CancelResult(task=task, already_cancelled=True)
        now = self._repos.clock()
        cancelled, event = task.transition(
            TaskState.CANCELLED,
            now,
            reason=reason or "cancelled",
            actor=principal.uid,
        )
        async with self._repos.transaction():
            await self._persist_cancel(
                cancelled, task.state, principal.uid, reason, request_id, now
            )
            await self._repos.events.publish(event)
        await self._notify(cancelled, "task.cancelled")
        return CancelResult(task=cancelled, already_cancelled=False)

    async def _persist_cancel(
        self,
        task: Task,
        from_state: TaskState,
        actor: str,
        reason: str,
        request_id: str,
        now: datetime,
    ) -> None:
        await self._repos.tasks.save(task)
        await self._audit.append(
            tenant_id=task.tenant_id,
            actor=actor,
            action="task.cancelled",
            resource_type="task",
            resource_id=task.id,
            payload={
                "task_id": task.id,
                "from_state": from_state.value,
                "reason": reason,
            },
            request_id=request_id,
        )
        await self._repos.outbox.append(
            OutboxEvent(
                topic="task.cancel_requested",
                tenant_id=task.tenant_id,
                payload={
                    "task_id": task.id,
                    "tenant_id": task.tenant_id,
                    "from_state": from_state.value,
                    "request_id": request_id,
                    "occurred_at": now.isoformat(),
                },
                created_at=now,
                request_id=request_id,
            )
        )

    async def authorized_task(
        self, principal: Principal, tenant_id: str | None, task_id: str
    ) -> Task:
        """Public read used by distribution/notification integrations."""

        return await self._authorized_task(principal, tenant_id, task_id)

    async def _authorized_task(
        self, principal: Principal, tenant_id: str | None, task_id: str
    ) -> Task:
        task = await self._repos.tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        if principal.role == "employee" and (
            task.tenant_id != tenant_id or task.owner_uid != principal.uid
        ):
            raise NotFound("task not found")
        if principal.role == "tenant-admin" and task.tenant_id != tenant_id:
            raise NotFound("task not found")
        if (
            principal.role == "platform-admin"
            and tenant_id is not None
            and task.tenant_id != tenant_id
        ):
            raise NotFound("task not found")
        return task