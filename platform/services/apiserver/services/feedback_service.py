"""User metric feedback storage (Spec 15 §2; product decision Q19)."""

from __future__ import annotations

import uuid

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.feedback import FeedbackCreate
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.errors import NotFound, UpstreamError
from tidal.models import FeedbackRecord, Task


class FeedbackService:
    def __init__(
        self, repos: RepoBundle, settings: APISettings, audit: AuditService
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._audit = audit

    async def submit(
        self,
        *,
        principal: Principal,
        task_id: str,
        payload: FeedbackCreate,
        request_id: str = "",
    ) -> FeedbackRecord:
        task = await self._owned_task(principal, task_id)
        store = self._repos.feedback
        if store is None:
            raise UpstreamError("feedback store is not configured")
        record = FeedbackRecord(
            id=uuid.uuid4().hex,
            tenant_id=task.tenant_id,
            owner_uid=task.owner_uid,
            task_id=task.id,
            time_saved_hours=payload.time_saved_hours,
            quality_rating=payload.quality_rating,
            usefulness=payload.usefulness,
            suggestions=payload.suggestions,
            created_at=self._repos.clock(),
        )
        async with self._repos.transaction():
            await store.append(record)
            await self._audit.append(
                tenant_id=task.tenant_id,
                actor=principal.uid,
                action="feedback.submitted",
                resource_type="task",
                resource_id=task.id,
                payload={
                    "task_id": task.id,
                    "feedback_id": record.id,
                    "time_saved_hours": record.time_saved_hours,
                    "quality_rating": record.quality_rating,
                    "usefulness": record.usefulness,
                    # Suggestions stay on the task record for agent improvement.
                    "suggestions": record.suggestions,
                },
                request_id=request_id,
            )
        return record

    async def latest_for_task(
        self, *, principal: Principal, task_id: str
    ) -> FeedbackRecord | None:
        """Return the owner's most recent feedback (console GET contract)."""

        await self._owned_task(principal, task_id)
        store = self._repos.feedback
        if store is None:
            raise UpstreamError("feedback store is not configured")
        records = await store.list_for_task(task_id)
        if not records:
            return None
        return max(records, key=lambda row: (row.created_at, row.id))

    async def _owned_task(self, principal: Principal, task_id: str) -> Task:
        task = await self._repos.tasks.get(task_id)
        if task is None or task.owner_uid != principal.uid:
            raise NotFound("task not found")
        return task


__all__ = ["FeedbackService"]