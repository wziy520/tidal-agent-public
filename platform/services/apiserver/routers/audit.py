"""Audit query and hash-chain verification routes (US-019)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_audit_service, get_settings
from services.apiserver.envelopes import paginated_response
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.errors import ForbiddenError, ValidationError

router = APIRouter(prefix="/audit", tags=["audit"])


def _scoped_tenant(
    principal: Principal, requested: str | None
) -> tuple[str | None, str | None]:
    if principal.role in {"platform-admin", "auditor"}:
        return requested, None
    if requested is not None and requested != principal.tenant_id:
        raise ForbiddenError("cross-tenant audit access is not allowed")
    actor = principal.uid if principal.role == "employee" else None
    return principal.tenant_id, actor


def _page_limit(limit: int, settings: APISettings) -> int:
    if limit > settings.audit_page_max:
        raise ValidationError(f"limit must be <= {settings.audit_page_max}")
    return limit


@router.get("")
async def query_audit(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[AuditService, Depends(get_audit_service)],
    settings: Annotated[APISettings, Depends(get_settings)],
    tenant_id: Annotated[str | None, Query()] = None,
    actor: Annotated[str | None, Query()] = None,
    action: Annotated[str | None, Query()] = None,
    from_ts: Annotated[datetime | None, Query(alias="from")] = None,
    to_ts: Annotated[datetime | None, Query(alias="to")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1)] = 20,
):
    scoped_tenant, forced_actor = _scoped_tenant(principal, tenant_id)
    rows, total = await service.query(
        tenant_id=scoped_tenant,
        actor=forced_actor or actor,
        action=action,
        from_ts=from_ts,
        to_ts=to_ts,
        page=page,
        limit=_page_limit(limit, settings),
    )
    return paginated_response(
        [row.model_dump(mode="json") for row in rows], total, page, limit
    )


@router.get("/verify")
async def verify_chain(
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin", "auditor"))
    ],
    service: Annotated[AuditService, Depends(get_audit_service)],
    tenant_id: Annotated[str | None, Query()] = None,
    from_seq: Annotated[int, Query(ge=1)] = 1,
    to_seq: Annotated[int | None, Query(ge=1)] = None,
):
    scoped_tenant, _actor = _scoped_tenant(principal, tenant_id)
    result = await service.verify(
        tenant_id=scoped_tenant, from_seq=from_seq, to_seq=to_seq
    )
    return result.model_dump(mode="json")