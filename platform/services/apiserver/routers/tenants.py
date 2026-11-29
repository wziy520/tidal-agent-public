"""Tenant administration routes (US-001 / US-018)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_audit_service, get_repos, get_tenant_service
from services.apiserver.envelopes import ok, paginated_response
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.tenants import (
    TenantCreate,
    TenantQuotaIn,
    TenantQuotaPatch,
    TenantUpdate,
)
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.tenant_service import TenantService
from tidal.errors import NotFound

router = APIRouter(prefix="/tenants", tags=["tenants"])
ReposDep = Annotated[RepoBundle, Depends(get_repos)]


class TenantOrgBinding(BaseModel):
    """Additive E1 binding of a tenant to a governance org unit."""

    model_config = ConfigDict(extra="forbid")

    org_unit_id: str | None = Field(default=None, max_length=128)
    bu: str | None = Field(default=None, max_length=128)
    data_domain: str | None = Field(default=None, max_length=128)
    sovereignty_profile: str | None = Field(default=None, max_length=64)


@router.get("")
async def list_tenants(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[TenantService, Depends(get_tenant_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    rows, total = await service.list_tenants(principal, page=page, limit=limit)
    return paginated_response(
        [row.model_dump(mode="json") for row in rows], total, page, limit
    )


@router.post("", status_code=201)
async def create_tenant(
    payload: TenantCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    service: Annotated[TenantService, Depends(get_tenant_service)],
):
    tenant = await service.create_tenant(
        payload, actor=principal.uid, request_id=request.state.request_id
    )
    return tenant.model_dump(mode="json")


@router.get("/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[TenantService, Depends(get_tenant_service)],
):
    tenant = await service.get_tenant(principal, tenant_id)
    return tenant.model_dump(mode="json")


@router.put("/{tenant_id}")
async def update_tenant(
    tenant_id: str,
    payload: TenantUpdate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    service: Annotated[TenantService, Depends(get_tenant_service)],
):
    tenant = await service.update_tenant(
        tenant_id,
        payload,
        actor=principal.uid,
        request_id=request.state.request_id,
    )
    return tenant.model_dump(mode="json")


@router.patch(
    "/{tenant_id}/quota",
    summary="Update only a tenant's quota",
    description="Platform-admin shortcut used by the console quota editor.",
)
async def patch_tenant_quota(
    tenant_id: str,
    payload: TenantQuotaPatch,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    service: Annotated[TenantService, Depends(get_tenant_service)],
    repos: ReposDep,
):
    current = await repos.tenants.get(tenant_id)
    if current is None:
        raise NotFound("tenant not found")
    merged = current.quota.model_dump()
    merged.update(payload.model_dump(exclude_none=True))
    tenant = await service.update_tenant(
        tenant_id,
        TenantUpdate(quota=TenantQuotaIn(**merged)),
        actor=principal.uid,
        request_id=request.state.request_id,
    )
    return tenant.model_dump(mode="json")


@router.put("/{tenant_id}/org")
async def bind_tenant_org(
    tenant_id: str,
    payload: TenantOrgBinding,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    audit: Annotated[AuditService, Depends(get_audit_service)],
    repos: ReposDep,
):
    tenant = await repos.tenants.get(tenant_id)
    if tenant is None:
        raise NotFound("tenant not found")
    fields = {
        key: value
        for key, value in payload.model_dump().items()
        if value is not None
    }
    updated = tenant.model_copy(update=fields) if fields else tenant
    await repos.tenants.save(updated)
    await audit.append(
        tenant_id=tenant_id,
        actor=principal.uid,
        action="tenant.org_bound",
        resource_type="tenant",
        resource_id=tenant_id,
        payload={"changed_fields": sorted(fields)},
        request_id=request.state.request_id,
    )
    return ok(updated.model_dump(mode="json"))