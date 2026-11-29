"""Periodic subscription API (CRUD, presets and cron triggering).

Subscriptions are owned by the calling principal (owner isolation is enforced
by the service).  ``POST /internal/v1/subscriptions/trigger-due`` is the
service-token endpoint a Kubernetes CronJob (or the in-process ticker) calls
to submit every due run.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import (
    get_current_user,
    require_roles,
    require_service,
    require_tenant_scope,
)
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.subscription_service import (
    SubscriptionRecord,
    SubscriptionService,
)
from tidal.errors import UpstreamError
from tidal.models import TaskType

# Periodic subscriptions ship in the published OpenAPI document and the
# console api-contract snapshot (the 14 periodic stories are first-class
# product surface, not an internal API).
router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])
internal_router = APIRouter(
    prefix="/internal/v1", tags=["internal"], include_in_schema=False
)

WRITE_ROLES = ("employee", "tenant-admin", "platform-admin")


class SubscriptionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1, max_length=64)
    cron: str | None = Field(default=None, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    title: str | None = Field(default=None, max_length=200)
    task_type: TaskType | None = None
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool = True


class SubscriptionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str | None = Field(default=None, min_length=1, max_length=64)
    cron: str | None = Field(default=None, max_length=128)
    params: dict[str, Any] | None = None
    title: str | None = Field(default=None, max_length=200)
    task_type: TaskType | None = None
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None


def get_subscription_service(request: Request) -> SubscriptionService:
    service = getattr(request.app.state, "subscription_service", None)
    if service is None:
        raise UpstreamError("subscription service is not configured")
    return service


def _read(record: SubscriptionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "owner_uid": record.owner_uid,
        "workflow_id": record.workflow_id,
        "title": record.title,
        "task_type": record.task_type,
        "cron": record.cron,
        "timezone": record.timezone,
        "params": dict(record.params),
        "enabled": record.enabled,
        "next_run_at": record.next_run_at,
        "last_run_at": record.last_run_at,
        "last_task_id": record.last_task_id,
        "last_error": record.last_error,
        "run_count": record.run_count,
        "failure_count": record.failure_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


@router.post("", status_code=201, summary="Create a periodic subscription")
async def create_subscription(
    payload: SubscriptionCreateRequest,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
    request: Request,
):
    record = await service.create(
        principal=principal,
        tenant_id=tenant_id,
        workflow_id=payload.workflow_id,
        cron=payload.cron,
        params=payload.params,
        title=payload.title,
        task_type=payload.task_type.value if payload.task_type else None,
        timezone=payload.timezone,
        enabled=payload.enabled,
        request_id=request.state.request_id,
    )
    return json_response(ok(_read(record)), status_code=201)


@router.get("/presets", summary="List the 14 periodic story presets")
async def list_presets(
    principal: Annotated[Principal, Depends(get_current_user)],  # noqa: ARG001
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
):
    return json_response(ok(service.periodic_presets()))


@router.get("", summary="List the caller's subscriptions")
async def list_subscriptions(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
):
    records = await service.list_subscriptions(principal=principal)
    return json_response(ok([_read(record) for record in records]))


@router.get("/{subscription_id}", summary="Get one subscription")
async def get_subscription(
    subscription_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
):
    record = await service.get(principal=principal, subscription_id=subscription_id)
    return json_response(ok(_read(record)))


@router.patch("/{subscription_id}", summary="Update a subscription")
async def update_subscription(
    subscription_id: str,
    payload: SubscriptionUpdateRequest,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
    request: Request,
):
    changes = payload.model_dump(exclude_unset=True)
    if "task_type" in changes and changes["task_type"] is not None:
        changes["task_type"] = changes["task_type"].value
    record = await service.update(
        principal=principal,
        subscription_id=subscription_id,
        changes=changes,
        request_id=request.state.request_id,
    )
    return json_response(ok(_read(record)))


@router.delete("/{subscription_id}", summary="Delete a subscription")
async def delete_subscription(
    subscription_id: str,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
    request: Request,
):
    record = await service.delete(
        principal=principal,
        subscription_id=subscription_id,
        request_id=request.state.request_id,
    )
    return json_response(ok({"id": record.id, "deleted": True}))


@router.post(
    "/{subscription_id}/trigger",
    status_code=202,
    summary="Trigger one subscription run now",
)
async def trigger_subscription(
    subscription_id: str,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
    request: Request,
):
    task_id = await service.trigger(
        principal=principal,
        subscription_id=subscription_id,
        request_id=request.state.request_id,
    )
    return json_response(
        ok({"subscription_id": subscription_id, "task_id": task_id}),
        status_code=202,
    )


@internal_router.post(
    "/subscriptions/trigger-due",
    summary="Submit every due subscription (service token)",
)
async def trigger_due_subscriptions(
    service: Annotated[SubscriptionService, Depends(get_subscription_service)],
    principal: Annotated[Principal, Depends(require_service)],  # noqa: ARG001
):
    report = await service.trigger_due()
    return json_response(ok(report))