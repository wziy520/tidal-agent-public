"""Organisation, membership, project-grant and clearance APIs (E1-T10)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.authz_dep import (
    can_view_subject,
    get_org_directory,
    resolve_subject,
)
from services.apiserver.deps import get_audit_service, get_repos
from services.apiserver.envelopes import json_response, ok, paginated_response
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.services.audit_service import AuditService
from tidal.errors import Conflict, ForbiddenError, NotFound
from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
    ProjectGrant,
    validate_org_tree,
)
from tidal.quota_tree import OrgQuota

router = APIRouter(tags=["org"])
ReposDep = Annotated[RepoBundle, Depends(get_repos)]


class OrgUnitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    parent_id: str | None = Field(default=None, max_length=128)
    kind: OrgKind
    name: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1, max_length=512)
    cost_center: str | None = Field(default=None, max_length=128)
    data_domain: str | None = Field(default=None, max_length=128)
    sovereignty_profile: str | None = Field(default=None, max_length=64)

    def to_unit(self) -> OrgUnit:
        return OrgUnit(**self.model_dump())


class OrgQuotaUpsert(BaseModel):
    """Hierarchical quota node (ancestor-min is applied at submit/admission)."""

    model_config = ConfigDict(extra="forbid")

    parent_id: str | None = Field(default=None, max_length=128)
    max_concurrent: int | None = Field(default=None, ge=0)
    daily_cpu_hours: float | None = Field(default=None, ge=0.0)
    daily_tokens: int | None = Field(default=None, ge=0)
    weight: float = Field(default=1.0, gt=0.0)
    borrow_limit: float = Field(default=0.0, ge=0.0)


class MembershipUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_unit_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=200)
    employment_type: Literal["full_time", "contractor", "intern"] = "full_time"
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    status: Literal["active", "suspended", "terminated"] = "active"


class GrantCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str = Field(min_length=1, max_length=128)
    role: Literal["viewer", "contributor", "reviewer", "owner"] = "viewer"
    data_levels: frozenset[DataLevel] = Field(min_length=1)
    need_to_know: bool = False
    sponsor: str = Field(min_length=1, max_length=128)
    expires_at: datetime


class ClearanceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str = Field(min_length=1, max_length=128)
    level: DataLevel
    scope: str = Field(min_length=1, max_length=128)
    basis: str = Field(min_length=1, max_length=256)
    reviewed_at: datetime
    expires_at: datetime


def _paged(rows: list, page: int, limit: int) -> tuple[list, int]:
    start = (page - 1) * limit
    return rows[start : start + limit], len(rows)


def _within_subtree(base: OrgUnit, unit: OrgUnit) -> bool:
    return unit.path == base.path or unit.path.startswith(f"{base.path}/")


async def _tenant_scope_unit(
    principal: Principal, repos: RepoBundle, directory
) -> OrgUnit | None:
    """Resolve the org subtree a tenant-admin is allowed to administer."""

    if principal.role != "tenant-admin":
        return None
    tenant = await repos.tenants.get(principal.tenant_id)
    unit_id = tenant.org_unit_id if tenant is not None else None
    if not unit_id:
        raise ForbiddenError("tenant-admin has no organisation scope")
    unit = await directory.get(unit_id)
    if unit is None:
        raise ForbiddenError("tenant-admin organisation scope is not provisioned")
    return unit


async def _assert_unit_in_tenant_scope(
    principal: Principal, repos: RepoBundle, directory, unit: OrgUnit
) -> None:
    base = await _tenant_scope_unit(principal, repos, directory)
    if base is not None and not _within_subtree(base, unit):
        raise ForbiddenError("org unit is outside the caller's tenant scope")


async def _assert_subject_in_tenant_scope(
    principal: Principal, repos: RepoBundle, directory, uid: str
) -> None:
    base = await _tenant_scope_unit(principal, repos, directory)
    if base is None:
        return
    membership = await directory.by_uid(uid)
    unit = (
        await directory.get(membership.org_unit_id)
        if membership is not None
        else None
    )
    if unit is None or not _within_subtree(base, unit):
        raise ForbiddenError("member is outside the caller's tenant scope")


@router.get("/org/units")
async def list_org_units(
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
    parent_id: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    rows = (
        await directory.children(parent_id)
        if parent_id is not None
        else await directory.list_units()
    )
    items, total = _paged(rows, page, limit)
    return paginated_response(
        [unit.model_dump(mode="json") for unit in items], total, page, limit
    )


@router.post("/org/units", status_code=201)
async def create_org_unit(
    payload: OrgUnitCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    directory: Annotated[object, Depends(get_org_directory)],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    unit = payload.to_unit()
    existing = await directory.get(unit.id)
    if existing is not None:
        if existing == unit:
            return json_response(ok(existing.model_dump(mode="json")))
        raise Conflict("org unit id already exists")
    units = await directory.list_units()
    if unit.parent_id is not None and not any(
        item.id == unit.parent_id for item in units
    ):
        raise NotFound("parent org unit not found")
    validate_org_tree((*units, unit))
    await directory.save(unit)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="org.unit_created",
        resource_type="org_unit",
        resource_id=unit.id,
        payload={"path": unit.path, "kind": unit.kind.value},
        request_id=request.state.request_id,
    )
    return ok(unit.model_dump(mode="json"))


@router.get("/org/units/{unit_id}/quota")
async def get_org_quota(
    unit_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
):
    del principal
    if await directory.get(unit_id) is None:
        raise NotFound("org unit not found")
    quota = await directory.get_quota(unit_id)
    return ok(None if quota is None else quota.model_dump(mode="json"))


@router.put("/org/units/{unit_id}/quota")
async def upsert_org_quota(
    unit_id: str,
    payload: OrgQuotaUpsert,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    directory: Annotated[object, Depends(get_org_directory)],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    unit = await directory.get(unit_id)
    if unit is None:
        raise NotFound("org unit not found")
    quota = OrgQuota(
        org_unit_id=unit_id,
        parent_id=payload.parent_id
        if payload.parent_id is not None
        else unit.parent_id,
        max_concurrent=payload.max_concurrent,
        daily_cpu_hours=payload.daily_cpu_hours,
        daily_tokens=payload.daily_tokens,
        weight=payload.weight,
        borrow_limit=payload.borrow_limit,
    )
    await directory.save_quota(quota)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="org.quota_updated",
        resource_type="org_quota",
        resource_id=unit_id,
        payload=quota.model_dump(mode="json"),
        request_id=request.state.request_id,
    )
    return ok(quota.model_dump(mode="json"))


@router.get("/org/members/{uid}")
async def get_membership(
    uid: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
    repos: ReposDep,
):
    if not can_view_subject(principal, uid):
        raise ForbiddenError("cannot view another member")
    membership = await directory.by_uid(uid)
    if membership is None:
        raise NotFound("membership not found")
    await _assert_subject_in_tenant_scope(principal, repos, directory, uid)
    return ok(membership.model_dump(mode="json"))


@router.put("/org/members/{uid}")
async def upsert_membership(
    uid: str,
    payload: MembershipUpsert,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin"))
    ],
    directory: Annotated[object, Depends(get_org_directory)],
    audit: Annotated[AuditService, Depends(get_audit_service)],
    repos: ReposDep,
):
    target_unit = await directory.get(payload.org_unit_id)
    if target_unit is None:
        raise NotFound("org unit not found")
    await _assert_unit_in_tenant_scope(principal, repos, directory, target_unit)
    if await directory.by_uid(uid) is not None:
        # A tenant admin may onboard new members into their subtree but must
        # not claim (or move) a member that belongs to another tenant.
        await _assert_subject_in_tenant_scope(principal, repos, directory, uid)
    now = repos.clock()
    membership = Membership(
        uid=uid,
        org_unit_id=payload.org_unit_id,
        title=payload.title,
        employment_type=payload.employment_type,
        valid_from=payload.valid_from or now,
        valid_to=payload.valid_to,
        status=payload.status,
    )
    await directory.save_membership(membership)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="org.membership_upserted",
        resource_type="membership",
        resource_id=uid,
        payload={"org_unit_id": membership.org_unit_id, "status": membership.status},
        request_id=request.state.request_id,
    )
    return ok(membership.model_dump(mode="json"))


@router.get("/org/members/{uid}/attributes")
async def member_attributes(
    uid: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
    repos: ReposDep,
):
    if principal.uid != uid:
        raise ForbiddenError("policy attributes are only visible to the subject")
    subject = await resolve_subject(
        principal, directory=directory, now=repos.clock()
    )
    return ok(subject.model_dump(mode="json", exclude={"nationality", "residency"}))


@router.get("/projects/{project_id}/grants")
async def list_grants(
    project_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
    repos: ReposDep,
    uid: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    target_uid = uid or principal.uid
    if not can_view_subject(principal, target_uid):
        raise ForbiddenError("cannot view another member's grants")
    await _assert_subject_in_tenant_scope(
        principal, repos, directory, target_uid
    )
    rows = [
        grant
        for grant in await directory.list_grants(target_uid)
        if grant.project_id == project_id
    ]
    items, total = _paged(rows, page, limit)
    return paginated_response(
        [grant.model_dump(mode="json") for grant in items], total, page, limit
    )


@router.post("/projects/{project_id}/grants", status_code=201)
async def create_grant(
    project_id: str,
    payload: GrantCreate,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin"))
    ],
    directory: Annotated[object, Depends(get_org_directory)],
    audit: Annotated[AuditService, Depends(get_audit_service)],
    repos: ReposDep,
):
    await _assert_subject_in_tenant_scope(
        principal, repos, directory, payload.uid
    )
    grant = ProjectGrant(
        uid=payload.uid,
        project_id=project_id,
        role=payload.role,
        data_levels=payload.data_levels,
        need_to_know=payload.need_to_know,
        sponsor=payload.sponsor,
        expires_at=payload.expires_at,
    )
    await directory.save_grant(grant)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="org.grant_created",
        resource_type="project_grant",
        resource_id=f"{grant.uid}:{grant.project_id}",
        payload={
            "uid": grant.uid,
            "project_id": grant.project_id,
            "role": grant.role,
            "need_to_know": grant.need_to_know,
        },
        request_id=request.state.request_id,
    )
    return ok(grant.model_dump(mode="json"))


@router.get("/clearances")
async def list_clearances(
    principal: Annotated[Principal, Depends(get_current_user)],
    directory: Annotated[object, Depends(get_org_directory)],
    repos: ReposDep,
    uid: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    target_uid = uid or principal.uid
    if not can_view_subject(principal, target_uid):
        raise ForbiddenError("cannot view another member's clearances")
    await _assert_subject_in_tenant_scope(
        principal, repos, directory, target_uid
    )
    rows = await directory.list_clearances(target_uid)
    items, total = _paged(rows, page, limit)
    return paginated_response(
        [clearance.model_dump(mode="json") for clearance in items],
        total,
        page,
        limit,
    )


@router.post("/clearances", status_code=201)
async def create_clearance(
    payload: ClearanceCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    directory: Annotated[object, Depends(get_org_directory)],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    clearance = Clearance(**payload.model_dump())
    await directory.save_clearance(clearance)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="org.clearance_created",
        resource_type="clearance",
        resource_id=f"{clearance.uid}:{clearance.scope}",
        payload={"uid": clearance.uid, "level": clearance.level.value},
        request_id=request.state.request_id,
    )
    return ok(clearance.model_dump(mode="json"))