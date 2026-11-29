"""Internal virtual-key issuance/revocation endpoints (E3-T2/T8).

Only client-credentials service tokens may call these routes.  The task key is
returned exactly once and must be injected through a projected token/CSI mount;
the runner never places it in an environment variable.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import error_envelope, json_response, ok
from services.modelgateway.virtual_keys import VirtualKeyRegistry
from tidal.errors import ValidationError

router = APIRouter(prefix="/internal/v1/model-keys", tags=["model-keys"])


class IssueModelKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_token: str = Field(min_length=1, repr=False)
    owner_uid: str = Field(min_length=1)
    ttl_s: int = Field(gt=0)
    tenant_id: str | None = None
    task_id: str | None = None
    allowed_models: list[str] | None = None
    budget: int | None = Field(default=None, gt=0)
    rpm: int | None = Field(default=None, gt=0)
    tpm: int | None = Field(default=None, gt=0)


def _registry(request: Request) -> VirtualKeyRegistry | None:
    return getattr(request.app.state, "virtual_key_registry", None)


def _unavailable() -> JSONResponse:
    return json_response(
        error_envelope("SERVICE_UNAVAILABLE", "virtual key registry is not configured"),
        status_code=503,
    )


@router.post("", status_code=201)
async def issue_model_key(
    payload: IssueModelKeyRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    registry = _registry(request)
    if registry is None:
        return _unavailable()
    models = (
        frozenset(payload.allowed_models) if payload.allowed_models is not None else None
    )
    if payload.task_id:
        if not payload.tenant_id:
            raise ValidationError("task keys require tenant_id")
        issued = await registry.issue_task(
            parent_token=payload.parent_token,
            task_id=payload.task_id,
            owner_uid=payload.owner_uid,
            ttl_s=payload.ttl_s,
            allowed_models=models,
            budget=payload.budget,
            rpm=payload.rpm,
            tpm=payload.tpm,
        )
    else:
        if not payload.tenant_id or not models:
            raise ValidationError("tenant keys require tenant_id and allowed_models")
        issued = await registry.issue_tenant(
            parent_token=payload.parent_token,
            tenant_id=payload.tenant_id,
            owner_uid=payload.owner_uid,
            allowed_models=models,
            ttl_s=payload.ttl_s,
            budget=payload.budget,
            rpm=payload.rpm,
            tpm=payload.tpm,
        )
    return json_response(
        ok(
            {
                "key": issued.key.model_dump(mode="json"),
                "token": issued.token,
                "issued_by": principal.uid,
            }
        ),
        status_code=201,
    )


@router.post("/{key_id}/revoke")
async def revoke_model_key(
    key_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    registry = _registry(request)
    if registry is None:
        return _unavailable()
    revoked = await registry.revoke(key_id, actor=principal.uid)
    return json_response(ok({"key_id": key_id, "revoked": revoked}))