"""Daily usage/showback reports (JSON and CSV)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from services.apiserver.auth.deps import get_current_user
from services.apiserver.auth.jwt import Principal
from services.apiserver.authz_dep import resolve_subject
from services.apiserver.data_read_gateway import (
    DataReadGateway,
    DataReadRequest,
    ReadOperation,
)
from services.apiserver.deps import get_usage_service
from services.apiserver.envelopes import paginated_response
from services.apiserver.schemas.audit import UsageDailyRow
from services.apiserver.services.usage_service import UsageService
from tidal.errors import ForbiddenError
from tidal.sovereignty import DataLevel

router = APIRouter(prefix="/usage", tags=["usage"])


def _resolve_tenant(principal: Principal, requested: str | None) -> str | None:
    if principal.role in {"platform-admin", "auditor"}:
        return requested
    if requested is not None and requested != principal.tenant_id:
        raise ForbiddenError("cross-tenant usage access is not allowed")
    return principal.tenant_id


async def _authorize_export(
    request: Request,
    principal: Principal,
    tenant_id: str,
    rows: list[UsageDailyRow],
) -> list[UsageDailyRow]:
    """PEP-4: every CSV export passes the data-read gateway first.

    The decision is audited before bytes are returned; a deny yields 403 and
    an audit outage yields 503 (fail closed), never an unaudited export.
    """

    gateway: DataReadGateway | None = getattr(
        request.app.state, "data_read_gateway", None
    )
    if gateway is None:
        return rows
    now = request.app.state.repos.clock()
    directory = getattr(request.app.state, "org_directory", None)
    subject = await resolve_subject(principal, directory=directory, now=now)
    owner_bu = subject.bu or "platform"
    if not subject.bu:
        # Usage aggregates are platform-scoped metadata; avoid a false
        # cross-BU denial for identities without an org membership.
        subject = subject.model_copy(update={"bu": owner_bu})
    result = await gateway.read(
        subject,
        DataReadRequest(
            tenant_id=tenant_id,
            level=DataLevel.L1,
            owner_bu=owner_bu,
            requested_prefix=f"tenants/{tenant_id}/usage/",
            rows=tuple(row.model_dump(mode="json") for row in rows),
            max_rows=100_000,
            operation=ReadOperation.EXPORT,
        ),
    )
    if not result.allowed:
        raise ForbiddenError(
            f"usage export denied: {result.reason}",
            code="data_export_denied",
        )
    return [UsageDailyRow.model_validate(row) for row in result.rows]


@router.get(
    "/top",
    summary="Top tenants by period CPU-hours and tokens",
    description=(
        "Platform-admin/auditor sees every tenant; other roles see only their "
        "own tenant so aggregates never leak across tenants."
    ),
)
async def top_usage(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[UsageService, Depends(get_usage_service)],
    tenant_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    days: Annotated[int | None, Query(ge=1, le=366)] = None,
):
    scoped = _resolve_tenant(principal, tenant_id)
    if principal.role not in {"platform-admin", "auditor"}:
        scoped = principal.tenant_id
    return await service.top(tenant_id=scoped, limit=limit, days=days)


@router.get("/daily")
async def daily_usage(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[UsageService, Depends(get_usage_service)],
    tenant_id: Annotated[str | None, Query()] = None,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    format: Annotated[Literal["json", "csv"], Query()] = "json",
):
    scoped = _resolve_tenant(principal, tenant_id)
    first, last = service.resolve_range(start, end)
    if format == "csv":
        rows, _total = await service.daily_rows(
            tenant_id=scoped, start=first, end=last, page=1, limit=100_000
        )
        rows = await _authorize_export(
            request, principal, scoped or principal.tenant_id, rows
        )
        payload = service.to_csv(rows)
        filename = f"tidal-usage-{scoped or 'all'}-{first}-{last}.csv"
        return Response(
            content=payload,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    rows, total = await service.daily_rows(
        tenant_id=scoped, start=first, end=last, page=page, limit=limit
    )
    return paginated_response(
        [row.model_dump(mode="json") for row in rows], total, page, limit
    )