"""Task template routes with versioned publishing (US-002)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from services.apiserver.auth.deps import (
    get_current_user,
    require_roles,
    require_tenant_scope,
)
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_template_service
from services.apiserver.envelopes import paginated_response
from services.apiserver.schemas.templates import TemplateCreate
from services.apiserver.services.template_service import TemplateService
from tidal.models import TaskType

router = APIRouter(prefix="/templates", tags=["templates"])


@router.get("")
async def list_templates(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[TemplateService, Depends(get_template_service)],
    task_type: Annotated[TaskType | None, Query()] = None,
    scope: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    records, total = await service.list_templates(
        principal,
        task_type=task_type,
        scope=scope,
        page=page,
        limit=limit,
    )
    return paginated_response(
        [record.model_dump(mode="json") for record in records], total, page, limit
    )


@router.get("/{template_id}")
async def get_template(
    template_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[TemplateService, Depends(get_template_service)],
):
    record = await service.get_template(principal, template_id)
    return record.model_dump(mode="json")


@router.post("", status_code=201)
async def create_template(
    payload: TemplateCreate,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin"))
    ],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[TemplateService, Depends(get_template_service)],
):
    record = await service.create_template(
        principal,
        payload,
        tenant_id=tenant_id,
        request_id=request.state.request_id,
    )
    return record.model_dump(mode="json")


@router.put("/{template_id}")
async def publish_template_version(
    template_id: str,
    payload: TemplateCreate,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin"))
    ],
    service: Annotated[TemplateService, Depends(get_template_service)],
):
    record = await service.publish_version(
        principal,
        template_id,
        payload,
        request_id=request.state.request_id,
    )
    return record.model_dump(mode="json")