"""Adoption / value / showback metrics endpoints (Spec 15 §3)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_metrics_service
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.metrics_service import MetricsService

router = APIRouter(prefix="/metrics", tags=["metrics"])
READ_ROLES = ("employee", "tenant-admin", "platform-admin", "auditor")
SHOWBACK_ROLES = ("tenant-admin", "platform-admin", "auditor")
PERIOD_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


@router.get(
    "/adoption",
    summary="Adoption rate and daily trend",
    description="adoption_rate = adopted / (adopted + rejected) for the period.",
)
async def adoption(
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
    service: Annotated[MetricsService, Depends(get_metrics_service)],
    period: Annotated[str | None, Query(pattern=PERIOD_PATTERN)] = None,
    tenant: Annotated[str | None, Query(max_length=64)] = None,
):
    metrics = await service.adoption(
        principal=principal, period=period, tenant=tenant
    )
    return json_response(ok(metrics.model_dump(mode="json")))


@router.get(
    "/value",
    summary="Hours saved, task count and quality average",
    description=(
        "Hours saved = configurable coefficient per task type, overridden by "
        "the user's own time_saved_hours feedback when present."
    ),
)
async def value(
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
    service: Annotated[MetricsService, Depends(get_metrics_service)],
    period: Annotated[str | None, Query(pattern=PERIOD_PATTERN)] = None,
    tenant: Annotated[str | None, Query(max_length=64)] = None,
):
    metrics = await service.value(
        principal=principal, period=period, tenant=tenant
    )
    return json_response(ok(metrics.model_dump(mode="json")))


@router.get(
    "/showback",
    summary="Department/tenant value dashboard",
    description="Usage + hours saved + adoption rate; replaces chargeback arbitration.",
)
async def showback(
    principal: Annotated[Principal, Depends(require_roles(*SHOWBACK_ROLES))],
    service: Annotated[MetricsService, Depends(get_metrics_service)],
    period: Annotated[str | None, Query(pattern=PERIOD_PATTERN)] = None,
    tenant: Annotated[str | None, Query(max_length=64)] = None,
):
    metrics = await service.showback(
        principal=principal, period=period, tenant=tenant
    )
    return json_response(ok(metrics.model_dump(mode="json")))