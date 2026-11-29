"""Personal access token management (Spec 11 section 2).

The plaintext token is returned exactly once in the creation response; list
and revoke only ever expose metadata.  ``DELETE`` is immediate: the token hash
is checked on every request.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.auth.pat import PatService
from services.apiserver.envelopes import json_response, ok
from tidal.errors import ForbiddenError, UpstreamError
from tidal.selfservice import PersonalAccessToken

router = APIRouter(prefix="/auth/pats", tags=["pats"])

WRITE_ROLES = ("employee", "tenant-admin", "platform-admin", "auditor")


class PatCreateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "name": "ci-nightly",
                "scopes": ["tasks:read", "tasks:write"],
                "expires_in_days": 30,
            }
        },
    )

    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list, max_length=20)
    expires_in_days: int | None = Field(default=None, ge=1)


def _service(request: Request) -> PatService:
    service = getattr(request.app.state, "pat_service", None)
    if service is None:
        raise UpstreamError("personal access token service is not configured")
    return service


def _metadata(record: PersonalAccessToken) -> dict[str, Any]:
    return {
        "id": record.id,
        "owner_uid": record.owner_uid,
        "name": record.name,
        "scopes": list(record.scopes),
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "revoked": record.revoked,
        "revoked_at": record.revoked_at,
        "created_at": record.created_at,
    }


def _reject_service(principal: Principal) -> None:
    if principal.is_service:
        raise ForbiddenError("service tokens cannot manage personal access tokens")


@router.post(
    "",
    status_code=201,
    summary="Create a personal access token",
    description=(
        "Creates a hashed PAT for the caller. The plaintext token is returned "
        "only in this response and is never retrievable afterwards."
    ),
    responses={
        201: {
            "description": "Token created; plaintext returned once",
            "content": {
                "application/json": {
                    "example": {
                        "success": True,
                        "data": {
                            "token": "pat_u1_xxx",
                            "pat": {
                                "id": "7f5c...",
                                "owner_uid": "u1",
                                "name": "ci-nightly",
                                "scopes": ["tasks:read", "tasks:write"],
                                "expires_at": "2026-12-20T13:00:00Z",
                            },
                        },
                        "error": None,
                        "meta": None,
                    }
                }
            },
        }
    },
)
async def create_pat(
    payload: PatCreateRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    _reject_service(principal)
    record, plaintext = await _service(request).create(
        principal=principal,
        name=payload.name,
        scopes=payload.scopes or None,
        expires_in_days=payload.expires_in_days,
        request_id=request.state.request_id,
    )
    data = {"token": plaintext, "pat": _metadata(record)}
    return json_response(
        ok(data), status_code=201, headers={"Cache-Control": "no-store"}
    )


@router.get(
    "",
    summary="List personal access tokens",
    description="Lists metadata for the caller's PATs; hashes and plaintext are never returned.",
)
async def list_pats(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
):
    _reject_service(principal)
    records = await _service(request).list(principal=principal)
    return json_response(
        ok([_metadata(record) for record in records]),
        headers={"Cache-Control": "no-store"},
    )


@router.delete(
    "/{pat_id}",
    summary="Revoke a personal access token",
    description="Revokes one of the caller's PATs. The token stops working immediately.",
)
async def revoke_pat(
    pat_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    _reject_service(principal)
    record = await _service(request).revoke(
        principal=principal, pat_id=pat_id, request_id=request.state.request_id
    )
    return json_response(ok(_metadata(record)))


__all__ = ["PatCreateRequest", "router"]