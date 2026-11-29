"""Notification preference API and internal event fan-out (US-026)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from services.apiserver.auth.deps import get_current_user, require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_notification_service
from services.apiserver.envelopes import json_response, ok
from services.apiserver.schemas.notifications import (
    NotificationPreferenceUpdate,
    NotifyRequest,
    TaskEventNotifyRequest,
    preference_to_read,
)
from services.apiserver.services.notification_service import (
    STATE_EVENTS,
    NotificationService,
)
from tidal.errors import NotFound

router = APIRouter(prefix="/notifications", tags=["notifications"])
internal_router = APIRouter(prefix="/internal/v1", tags=["internal"])


@router.get("/preferences")
async def get_preferences(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
):
    preference = await service.get_preference(principal.uid)
    read = preference_to_read(preference)
    return json_response(ok(read.model_dump(mode="json")))


@router.put("/preferences")
async def put_preferences(
    payload: NotificationPreferenceUpdate,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
):
    preference = await service.update_preference(
        principal=principal,
        channels=list(payload.channels),
        events=list(payload.events),
        im_webhook=payload.im_webhook,
        email=payload.email,
        request_id=request.state.request_id,
    )
    read = preference_to_read(preference)
    return json_response(ok(read.model_dump(mode="json")))


@internal_router.post("/notify")
async def internal_notify(
    payload: NotifyRequest,
    principal: Annotated[Principal, Depends(require_service)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
):
    delivered = await service.notify_event(payload.uid, payload.event, payload.payload)
    return json_response(ok({"delivered": delivered, "service": principal.service}))


@internal_router.post("/notifications/task-event")
async def internal_task_event(
    payload: TaskEventNotifyRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
    service: Annotated[NotificationService, Depends(get_notification_service)],
):
    task = await request.app.state.repos.tasks.get(payload.task_id)
    if task is None:
        raise NotFound("task not found")
    event = STATE_EVENTS.get(
        payload.to_state.value, f"task.{payload.to_state.value.lower()}"
    )
    delivered = await service.notify_task_state(
        task, event, request_id=request.state.request_id
    )
    return json_response(
        ok(
            {
                "task_id": task.id,
                "uid": task.owner_uid,
                "event": event,
                "delivered": delivered,
                "service": principal.service,
            }
        )
    )