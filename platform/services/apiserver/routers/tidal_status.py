"""Tidal status snapshot, headroom, throughput and queue position routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from services.apiserver.auth.deps import (
    get_current_user,
    require_tenant_scope,
    resolve_read_tenant,
)
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_status_service, get_task_service
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.status_service import MetricWindow, StatusService
from services.apiserver.services.task_service import TaskService

router = APIRouter(tags=["tidal-status"])


@router.get(
    "/tidal/status",
    summary="Tidal window, headroom, queue summary and quota",
)
async def tidal_status(
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[StatusService, Depends(get_status_service)],
):
    snapshot = await service.snapshot(tenant_id)
    warning = snapshot.pop("warning", None)
    envelope = ok(snapshot)
    if warning:
        envelope["meta"] = {"warning": warning}
    return json_response(envelope)


@router.get(
    "/tidal/headroom",
    summary="Current headroom snapshot",
)
async def tidal_headroom(
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[StatusService, Depends(get_status_service)],
):
    return await service.headroom(tenant_id)


@router.get(
    "/tidal/metrics",
    summary="Throughput history reconstructed from task timestamps",
)
async def tidal_metrics(
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[StatusService, Depends(get_status_service)],
    window: Annotated[MetricWindow, Query()] = "1h",
):
    rows = await service.metrics(tenant_id, window)
    return rows


@router.get("/queue/position/{task_id}")
async def queue_position(
    task_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
    service: Annotated[TaskService, Depends(get_task_service)],
):
    return await service.queue_position(
        principal=principal, tenant_id=tenant_id, task_id=task_id
    )