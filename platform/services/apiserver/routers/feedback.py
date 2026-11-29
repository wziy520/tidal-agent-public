"""User metric feedback endpoints (Spec 15 §2)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_feedback_service
from services.apiserver.envelopes import json_response, ok
from services.apiserver.schemas.feedback import FeedbackCreate, feedback_to_read
from services.apiserver.services.feedback_service import FeedbackService
from tidal.errors import NotFound

router = APIRouter(tags=["feedback"])
FEEDBACK_ROLES = ("employee", "tenant-admin", "platform-admin")


@router.post(
    "/tasks/{task_id}/feedback",
    status_code=201,
    summary="Submit value feedback for a task",
    description=(
        "Stores the owner's time-saved estimate, quality/usefulness ratings "
        "and suggestions; suggestions stay on the task audit record."
    ),
)
async def submit_feedback(
    task_id: str,
    payload: FeedbackCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*FEEDBACK_ROLES))],
    service: Annotated[FeedbackService, Depends(get_feedback_service)],
):
    record = await service.submit(
        principal=principal,
        task_id=task_id,
        payload=payload,
        request_id=request.state.request_id,
    )
    return json_response(
        ok(feedback_to_read(record).model_dump(mode="json")), status_code=201
    )


@router.get(
    "/tasks/{task_id}/feedback",
    summary="Get the latest value feedback for a task",
    description="Returns the owner's most recent feedback; 404 when none was submitted.",
)
async def get_feedback(
    task_id: str,
    principal: Annotated[Principal, Depends(require_roles(*FEEDBACK_ROLES))],
    service: Annotated[FeedbackService, Depends(get_feedback_service)],
):
    record = await service.latest_for_task(principal=principal, task_id=task_id)
    if record is None:
        raise NotFound("no feedback for this task")
    return json_response(ok(feedback_to_read(record).model_dump(mode="json")))