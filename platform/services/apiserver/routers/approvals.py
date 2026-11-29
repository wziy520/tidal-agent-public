"""Task approval gate endpoints (workflow ``approval_gate`` steps).

A gate is opened by the sandbox through the runner and appears here for the
listed approvers.  Signing is an ordinary authenticated API call so the
console can render the action next to the task; the workflow resumes on its
next attempt once the record is approved.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.task_approval_service import TaskApprovalService

router = APIRouter(prefix="/tasks", tags=["approvals"])
APPROVAL_ROLES = ("employee", "tenant-admin", "platform-admin")


def get_task_approval_service(request: Request) -> TaskApprovalService:
    return request.app.state.task_approval_service


@router.get(
    "/{task_id}/approvals",
    summary="List approval gates for a task",
)
async def list_approvals(
    task_id: str,
    principal: Annotated[Principal, Depends(require_roles(*APPROVAL_ROLES))],
    service: Annotated[
        TaskApprovalService, Depends(get_task_approval_service)
    ],
):
    rows = await service.list_for_task(principal=principal, task_id=task_id)
    return json_response(ok(rows))


@router.post(
    "/{task_id}/approvals/{approval_id}/approve",
    summary="Sign an approval gate",
)
async def approve(
    task_id: str,
    approval_id: str,
    principal: Annotated[Principal, Depends(require_roles(*APPROVAL_ROLES))],
    service: Annotated[
        TaskApprovalService, Depends(get_task_approval_service)
    ],
):
    record = await service.approve(
        principal=principal, task_id=task_id, approval_id=approval_id
    )
    return json_response(ok(record))


@router.post(
    "/{task_id}/approvals/{approval_id}/reject",
    summary="Reject an approval gate",
)
async def reject(
    task_id: str,
    approval_id: str,
    principal: Annotated[Principal, Depends(require_roles(*APPROVAL_ROLES))],
    service: Annotated[
        TaskApprovalService, Depends(get_task_approval_service)
    ],
):
    record = await service.reject(
        principal=principal, task_id=task_id, approval_id=approval_id
    )
    return json_response(ok(record))


__all__ = ["router"]