"""Autonomous review workbench endpoints (Spec 15 §1)."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_review_service, get_settings
from services.apiserver.envelopes import json_response, ok, paginated_response
from services.apiserver.schemas.review import (
    ReviewAdoptWithEditsRequest,
    ReviewRejectRequest,
)
from services.apiserver.services.review_service import ReviewDecision, ReviewService
from services.apiserver.settings import APISettings
from tidal.models import RiskLevel

router = APIRouter(prefix="/review", tags=["review"])
REVIEW_ROLES = ("employee", "tenant-admin", "platform-admin")


def _decision_payload(
    decision: ReviewDecision, *, edited: bool, action: str
) -> dict:
    task = decision.task
    return {
        "task_id": task.id,
        "action": action,
        "review_state": task.review_state,
        "adopted_at": task.adopted_at,
        "edited": edited,
        "distribution": decision.distribution,
        "distribution_receipt": decision.distribution_receipt,
        "notified": decision.notified,
        "rerun_task_id": decision.rerun_task_id,
    }


@router.get(
    "/queue",
    summary="List my pending review artifacts",
    description=(
        "Owner-scoped artifact cards for SUCCEEDED tasks, ordered high → "
        "medium → low risk and then newest first."
    ),
)
async def review_queue(
    principal: Annotated[Principal, Depends(require_roles(*REVIEW_ROLES))],
    service: Annotated[ReviewService, Depends(get_review_service)],
    settings: Annotated[APISettings, Depends(get_settings)],
    state: Annotated[
        Literal["pending", "adopted", "rejected", "adopted_edited", "all"],
        Query(),
    ] = "pending",
    risk: Annotated[RiskLevel | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
):
    effective = min(limit, settings.review_queue_page_max)
    rows, total = await service.list_queue(
        principal=principal,
        state=state,
        risk=risk,
        page=page,
        limit=effective,
    )
    return paginated_response(
        [row.model_dump(mode="json") for row in rows],
        total,
        page,
        effective,
    )


@router.get(
    "/{task_id}",
    summary="Review artifact detail",
    description="Diff/preview, AI self-review, lifecycle steps and risk flags.",
)
async def review_detail(
    task_id: str,
    principal: Annotated[Principal, Depends(require_roles(*REVIEW_ROLES))],
    service: Annotated[ReviewService, Depends(get_review_service)],
):
    detail = await service.detail(principal=principal, task_id=task_id)
    return json_response(ok(detail.model_dump(mode="json")))


@router.post(
    "/{task_id}/adopt",
    summary="Adopt an artifact",
    description=(
        "Marks the artifact adopted, triggers distribution (code → MR-only, "
        "files → user space), notifies the owner, writes audit + adoption event."
    ),
)
async def adopt(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*REVIEW_ROLES))],
    service: Annotated[ReviewService, Depends(get_review_service)],
):
    decision = await service.adopt(
        principal=principal,
        task_id=task_id,
        request_id=request.state.request_id,
    )
    return json_response(ok(_decision_payload(decision, edited=False, action="adopt")))


@router.post(
    "/{task_id}/reject",
    summary="Reject an artifact",
    description="Optionally queues an attached-feedback rerun linked to the original task.",
)
async def reject(
    task_id: str,
    payload: ReviewRejectRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*REVIEW_ROLES))],
    service: Annotated[ReviewService, Depends(get_review_service)],
):
    decision = await service.reject(
        principal=principal,
        task_id=task_id,
        feedback=payload.feedback,
        rerun=payload.rerun,
        request_id=request.state.request_id,
    )
    body = _decision_payload(decision, edited=False, action="reject")
    body["feedback"] = decision.item.rejection_feedback or ""
    body["rerun"] = bool(decision.rerun_task_id)
    return json_response(ok(body))


@router.post(
    "/{task_id}/adopt-with-edits",
    summary="Adopt an artifact after manual edits",
    description="Stores the human-edited artifact and adopts it (adopted_edited).",
)
async def adopt_with_edits(
    task_id: str,
    payload: ReviewAdoptWithEditsRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*REVIEW_ROLES))],
    service: Annotated[ReviewService, Depends(get_review_service)],
):
    decision = await service.adopt(
        principal=principal,
        task_id=task_id,
        request_id=request.state.request_id,
        edited_artifact=payload.edited_artifact,
    )
    return json_response(
        ok(_decision_payload(decision, edited=True, action="adopt_with_edits"))
    )