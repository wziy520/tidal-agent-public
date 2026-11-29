"""Chargeback settlement endpoints (D-016)."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from services.apiserver.auth.deps import require_roles, tenant_header
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_settings, get_settlement_service
from services.apiserver.envelopes import json_response, ok, paginated_response
from services.apiserver.schemas.settlements import (
    SettlementAction,
    SettlementChargebackRequest,
    SettlementGenerateRequest,
    settlement_to_read,
)
from services.apiserver.services.settlement_service import SettlementService
from services.apiserver.settings import APISettings
from tidal.errors import ForbiddenError

router = APIRouter(prefix="/settlements", tags=["settlements"])

READ_ROLES = ("tenant-admin", "platform-admin")
ACTION_ROLES = ("tenant-admin", "platform-admin")


def settlement_read_tenant(
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
) -> str | None:
    """Platform-admin sees all tenants; tenant-admin is pinned to their claim."""

    header = tenant_header(request)
    if header is not None:
        if principal.role != "platform-admin":
            raise ForbiddenError("X-Tenant-Id is restricted to platform-admin")
        return header
    if principal.role == "platform-admin":
        return None
    return principal.tenant_id


@router.get("")
async def list_settlements(
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
    tenant_id: Annotated[str | None, Depends(settlement_read_tenant)],
    service: Annotated[SettlementService, Depends(get_settlement_service)],
    settings: Annotated[APISettings, Depends(get_settings)],
    period: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
):
    effective = min(limit, settings.settlement_page_max)
    rows, total = await service.list(
        principal=principal,
        tenant_id=tenant_id,
        period=period,
        page=page,
        limit=effective,
    )
    items = [settlement_to_read(row).model_dump(mode="json") for row in rows]
    # meta.limit must match the page size actually applied by the service.
    return paginated_response(items, total, page, effective)


@router.post("/generate", status_code=201)
async def generate_settlement(
    payload: SettlementGenerateRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    service: Annotated[SettlementService, Depends(get_settlement_service)],
):
    if payload.tenant_id is None:
        records = await service.generate_for_all(
            principal=principal,
            period=payload.period,
            request_id=request.state.request_id,
        )
        return json_response(
            ok(
                [
                    settlement_to_read(record).model_dump(mode="json")
                    for record in records
                ]
            ),
            status_code=201,
        )
    record = await service.generate(
        principal=principal,
        tenant_id=payload.tenant_id,
        period=payload.period,
        request_id=request.state.request_id,
    )
    return json_response(
        ok(settlement_to_read(record).model_dump(mode="json")), status_code=201
    )


@router.post("/chargeback", status_code=201)
async def generate_chargeback(
    payload: SettlementChargebackRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    service: Annotated[SettlementService, Depends(get_settlement_service)],
):
    """Aggregate one period's settlements into per-BU chargeback lines."""

    lines = await service.chargeback(
        principal=principal,
        period=payload.period,
        request_id=request.state.request_id,
    )
    total = sum((line.amount for line in lines), start=Decimal("0"))
    body = {
        "period": payload.period,
        "currency": lines[0].currency if lines else "CNY",
        "total_amount": str(total),
        "lines": [
            {
                "bu": line.bu,
                "tenant_count": line.tenant_count,
                "cpu_hours": line.cpu_hours,
                "tokens": line.tokens,
                "amount": str(line.amount),
                "currency": line.currency,
                "settlement_ids": list(line.settlement_ids),
            }
            for line in lines
        ],
    }
    return json_response(ok(body), status_code=201)


@router.get(
    "/{settlement_id}/events",
    summary="Settlement state-registration timeline",
)
async def settlement_events(
    settlement_id: str,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
    tenant_id: Annotated[str | None, Depends(settlement_read_tenant)],
    service: Annotated[SettlementService, Depends(get_settlement_service)],
):
    events = await service.events(
        principal=principal, record_id=settlement_id, tenant_id=tenant_id
    )
    return [event.model_dump(mode="json") for event in events]


@router.post("/{settlement_id}/{action}")
async def transition_settlement(
    settlement_id: str,
    action: SettlementAction,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*ACTION_ROLES))],
    service: Annotated[SettlementService, Depends(get_settlement_service)],
):
    record = await service.transition(
        principal=principal,
        record_id=settlement_id,
        action=action,
        request_id=request.state.request_id,
    )
    return json_response(ok(settlement_to_read(record).model_dump(mode="json")))