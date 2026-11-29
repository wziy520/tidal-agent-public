"""Distribution listing and owner-scoped retry endpoints (US-025)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request

from services.apiserver.auth.deps import require_roles, tenant_header
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import (
    get_audit_service,
    get_distribution_service,
    get_task_service,
)
from services.apiserver.envelopes import json_response, ok, paginated
from services.apiserver.schemas.distributions import distribution_to_read
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.distribution_service import DistributionService
from services.apiserver.services.task_service import TaskService
from tidal.errors import ForbiddenError, NotFound

router = APIRouter(tags=["distributions"])
ROLES = ("employee", "tenant-admin", "platform-admin")
ISOLATION_ROLES = ("platform-admin", "auditor")
ISOLATION_AUDIT_LIMIT = 1000
_BLOCKED_REASONS = (
    "cross-",
    "cross tenant",
    "owner binding",
    "forbidden",
    "prefix",
    "policy",
    "not allowed",
)


def _scope_text(scope: Any) -> str:
    if isinstance(scope, dict):
        return json.dumps(scope, sort_keys=True, separators=(",", ":"))
    return "" if scope is None else str(scope)


def _result_for(payload: dict[str, Any], verified: bool) -> str:
    if not verified:
        return "blocked"
    state = str(payload.get("state") or "")
    if state in {"delivered", "conflict_mr"}:
        return "delivered"
    if state == "failed":
        reason = str(payload.get("reason") or "").lower()
        if any(token in reason for token in _BLOCKED_REASONS):
            return "blocked"
    return "failed"


def isolation_entry(
    payload: dict[str, Any], *, ts: datetime, action: str
) -> dict[str, Any]:
    """Project one distribution audit event into the isolation-audit view."""

    verified = bool(payload.get("owner_bind_verified", True))
    record_id = payload.get("distribution_id") or action
    return {
        "id": str(record_id),
        "owner_uid": str(payload.get("owner_uid") or payload.get("actor") or ""),
        "credential_id": str(payload.get("credential_id") or ""),
        "host": str(payload.get("host") or ""),
        "scope": _scope_text(payload.get("scope")),
        "owner_bind_verified": verified,
        "result": _result_for(payload, verified),
        "ts": ts.isoformat(),
    }


@router.get("/distributions/isolation-audit")
async def distribution_isolation_audit(
    principal: Annotated[Principal, Depends(require_roles(*ISOLATION_ROLES))],
    audit: Annotated[AuditService, Depends(get_audit_service)],
    owner_uid: Annotated[str | None, Query(max_length=128)] = None,
    result: Annotated[
        Literal["delivered", "failed", "blocked"] | None, Query()
    ] = None,
    owner_bind_verified: Annotated[bool | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=500)] = 20,
):
    entries, _total = await audit.query(
        tenant_id=None, page=1, limit=ISOLATION_AUDIT_LIMIT
    )
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in entries:
        if not entry.action.startswith("distribution."):
            continue
        payload = entry.payload
        record_id = str(payload.get("distribution_id") or entry.resource_id or "")
        if record_id and record_id in seen:
            continue
        if record_id:
            seen.add(record_id)
        items.append(isolation_entry(payload, ts=entry.ts, action=entry.action))
    owner_probe = (owner_uid or "").strip().lower()
    filtered = [
        item
        for item in items
        if (not owner_probe or owner_probe in item["owner_uid"].lower())
        and (result is None or item["result"] == result)
        and (
            owner_bind_verified is None
            or item["owner_bind_verified"] is owner_bind_verified
        )
    ]
    total = len(filtered)
    start = (page - 1) * limit
    page_items = filtered[start : start + limit]
    payload = paginated(page_items, total, page, limit)
    payload["meta"]["alerts"] = sum(
        1 for item in filtered if not item["owner_bind_verified"]
    )
    return json_response(payload)


def _task_scope(principal: Principal) -> str | None:
    return None if principal.role == "platform-admin" else principal.tenant_id


def distribution_read_tenant(
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*ROLES))],
) -> str | None:
    header = tenant_header(request)
    if header is not None:
        if principal.role != "platform-admin":
            raise ForbiddenError("X-Tenant-Id is restricted to platform-admin")
        return header
    return _task_scope(principal)


@router.get("/tasks/{task_id}/distributions")
async def list_distributions(
    task_id: str,
    principal: Annotated[Principal, Depends(require_roles(*ROLES))],
    tenant_id: Annotated[str | None, Depends(distribution_read_tenant)],
    tasks: Annotated[TaskService, Depends(get_task_service)],
    service: Annotated[DistributionService, Depends(get_distribution_service)],
):
    task = await tasks.authorized_task(principal, tenant_id, task_id)
    records = [
        record
        for record in await service.list_for_task(task.id)
        if record.owner_uid == task.owner_uid
    ]
    items = [distribution_to_read(record).model_dump(mode="json") for record in records]
    return json_response(ok(items))


@router.post("/distributions/{record_id}/retry")
async def retry_distribution(
    record_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*ROLES))],
    tasks: Annotated[TaskService, Depends(get_task_service)],
    service: Annotated[DistributionService, Depends(get_distribution_service)],
):
    record = await service.get(record_id)
    if record is None:
        raise NotFound("distribution not found")
    task = await tasks.authorized_task(principal, _task_scope(principal), record.task_id)
    # Contract §13.3: retry is owner-only.  Tenant admins keep read visibility
    # but must not re-run another employee's outbound distribution.
    if principal.role != "platform-admin" and task.owner_uid != principal.uid:
        raise NotFound("distribution not found")
    updated = await service.retry(
        principal_uid=principal.uid,
        record=record,
        task_owner_uid=task.owner_uid,
        tenant_id=task.tenant_id,
        request_id=request.state.request_id,
    )
    return json_response(ok(distribution_to_read(updated).model_dump(mode="json")))