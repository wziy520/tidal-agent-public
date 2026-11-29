"""Task approval API: list pending gates, sign or reject them.

The sandbox records the gate through the runner (which resolves ``role:*``
approvers); signing happens over the public API with the signer's own JWT.
Every transition is audited and persisted in the shared approval store.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import structlog

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.audit_service import AuditService
from tidal.clearance import can_view_review, effective_clearance
from tidal.errors import Conflict, ForbiddenError, NotFound, ValidationError
from tidal.task_approval import TaskApproval, TaskApprovalStore

LOGGER = structlog.get_logger("tidal.apiserver.task_approvals")

#: A concurrent signer can win between read and CAS; reload and re-apply.
CAS_ATTEMPTS = 5


def _read(record: TaskApproval, principal: Principal, now: datetime) -> dict[str, Any]:
    return {
        "approval_id": record.approval_id,
        "task_id": record.task_id,
        "action": record.action,
        "args_hash": record.args_hash,
        "policy": record.policy,
        "note": record.note,
        "required": record.required,
        "state": record.state,
        "approvers": list(record.approvers),
        "approved_by": list(record.approved_by),
        "signed_by_me": principal.uid in record.approved_by,
        "can_sign": (
            principal.uid in record.approvers
            and principal.uid not in record.approved_by
            and record.state == "pending"
            and now < record.expires_at
        ),
        "expires_at": record.expires_at.isoformat(),
        "created_at": record.created_at.isoformat(),
    }


class TaskApprovalService:
    def __init__(
        self,
        store: TaskApprovalStore,
        repos: RepoBundle,
        audit: AuditService,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._repos = repos
        self._audit = audit
        self._clock = clock

    async def list_for_task(
        self, *, principal: Principal, task_id: str
    ) -> list[dict[str, Any]]:
        task = await self._repos.tasks.get(task_id)
        if task is None:
            raise NotFound("task not found")
        records = await self._store.list_for_task(task_id)
        if not self._can_view(principal, task, records):
            raise NotFound("task not found")
        now = self._clock()
        return [_read(record, principal, now) for record in records]

    async def approve(
        self, *, principal: Principal, task_id: str, approval_id: str
    ) -> dict[str, Any]:
        for _attempt in range(CAS_ATTEMPTS):
            record = await self._require(principal, task_id, approval_id)
            now = self._clock()
            if record.state == "pending" and now >= record.expires_at:
                raise ValidationError("approval expired")
            updated = record.with_approval(principal.uid, now)
            stored = await self._store.compare_and_swap(
                updated, expected=record
            )
            if stored is None:
                # Another signer persisted between our read and write; reload
                # and re-apply so both signatures survive.
                continue
            await self._audit.append(
                tenant_id=stored.tenant_id,
                actor=principal.uid,
                action="task.approval_approved",
                resource_type="task",
                resource_id=stored.task_id,
                payload={
                    "task_id": stored.task_id,
                    "approval_id": stored.approval_id,
                    "action": stored.action,
                    "args_hash": stored.args_hash,
                    "state": stored.state,
                    "approved_by": list(stored.approved_by),
                    "required": stored.required,
                },
            )
            return _read(stored, principal, now)
        raise Conflict("approval changed concurrently; retry the signature")

    async def reject(
        self, *, principal: Principal, task_id: str, approval_id: str
    ) -> dict[str, Any]:
        for _attempt in range(CAS_ATTEMPTS):
            record = await self._require(principal, task_id, approval_id)
            updated = record.rejected(principal.uid)
            stored = await self._store.compare_and_swap(
                updated, expected=record
            )
            if stored is None:
                continue
            now = self._clock()
            await self._audit.append(
                tenant_id=stored.tenant_id,
                actor=principal.uid,
                action="task.approval_rejected",
                resource_type="task",
                resource_id=stored.task_id,
                payload={
                    "task_id": stored.task_id,
                    "approval_id": stored.approval_id,
                    "action": stored.action,
                    "state": stored.state,
                },
            )
            return _read(stored, principal, now)
        raise Conflict("approval changed concurrently; retry the rejection")

    async def _require(
        self, principal: Principal, task_id: str, approval_id: str
    ) -> TaskApproval:
        record = await self._store.get(approval_id)
        if record is None or record.task_id != task_id:
            raise NotFound("approval not found")
        if principal.role != "platform-admin" and (
            principal.tenant_id != record.tenant_id
        ):
            raise NotFound("approval not found")
        if principal.uid not in record.approvers:
            raise ForbiddenError(
                "only a listed approver may sign this gate",
                code="APPROVER_REQUIRED",
            )
        return record

    @staticmethod
    def _can_view(
        principal: Principal, task: Any, records: list[TaskApproval]
    ) -> bool:
        if principal.role == "platform-admin" and principal.tenant_id in (
            "",
            task.tenant_id,
        ):
            return True
        if principal.tenant_id != task.tenant_id:
            return False
        if any(principal.uid in record.approvers for record in records):
            return True
        return can_view_review(
            clearance=effective_clearance(
                clearance=task.clearance,
                data_level=task.data_level.value,
            ),
            owner_uid=task.owner_uid,
            reviewer_uid=task.reviewer_uid,
            actor_uid=principal.uid,
        )


__all__ = ["TaskApprovalService"]