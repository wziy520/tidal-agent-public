"""User credential vault, lease and sensitive-approval endpoints (US-023, E3)."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import get_current_user, require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_credential_service
from services.apiserver.envelopes import error_envelope, json_response, ok
from services.apiserver.schemas.credentials import (
    CredentialRead,
    CredentialRegisterRequest,
    credential_to_read,
)
from services.apiserver.services.credential_service import CredentialService
from tidal.errors import ForbiddenError, NotFound, ValidationError
from tidal.lease import ApprovalService, CredentialLease, LeaseService

router = APIRouter(prefix="/credentials", tags=["credentials"])

WRITE_ROLES = ("employee", "tenant-admin", "platform-admin")
ADMIN_ROLES = ("tenant-admin", "platform-admin")
# Leases carry no tenant id: only the platform-wide admin may administer
# another user's lease.  Tenant admins keep owner-only visibility so one
# tenant cannot reach into another tenant's running tasks.
PLATFORM_ADMIN_ROLES = ("platform-admin",)


@router.post(
    "",
    status_code=201,
    summary="Register a credential",
    description=(
        "Stores an owner-bound secret in the vault (envelope encrypted) and "
        "returns metadata only. The plaintext never leaves the vault."
    ),
)
async def register_credential(
    payload: CredentialRegisterRequest,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    service: Annotated[CredentialService, Depends(get_credential_service)],
):
    credential = await service.register(principal=principal, payload=payload)
    read = credential_to_read(credential)
    return json_response(ok(read.model_dump(mode="json")), status_code=201)


@router.get(
    "",
    summary="List my credentials",
    description="Lists metadata for the caller's credentials; no ciphertext or secret.",
)
async def list_credentials(
    principal: Annotated[Principal, Depends(get_current_user)],
    service: Annotated[CredentialService, Depends(get_credential_service)],
):
    rows = await service.list(principal=principal)
    reads: list[CredentialRead] = [credential_to_read(row) for row in rows]
    return json_response(ok([read.model_dump(mode="json") for read in reads]))


@router.delete(
    "/{credential_id}",
    summary="Revoke a credential",
    description="Revokes one of the caller's credentials; later vault.use calls fail closed.",
)
async def revoke_credential(
    credential_id: str,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
    service: Annotated[CredentialService, Depends(get_credential_service)],
):
    await service.revoke(principal=principal, cred_id=credential_id)
    return json_response(ok({"id": credential_id, "status": "revoked"}))


# --- credential leases (E3) ------------------------------------------------


class RevokePrefixRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_uid: str | None = None
    host: str | None = None
    reason: str = Field(min_length=1)


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["request", "approve", "reject"]
    task_id: str | None = None
    reason: str | None = None
    ttl_s: int | None = None
    approval_id: str | None = None


def _lease_service(request: Request) -> LeaseService | None:
    return getattr(request.app.state, "lease_service", None)


def _approval_service(request: Request) -> ApprovalService | None:
    return getattr(request.app.state, "approval_service", None)


def _unavailable(name: str) -> JSONResponse:
    return json_response(
        error_envelope("SERVICE_UNAVAILABLE", f"{name} is not configured"),
        status_code=503,
    )


def _check_lease_owner(principal: Principal, lease: CredentialLease) -> None:
    if (
        principal.uid != lease.owner_uid
        and principal.role not in PLATFORM_ADMIN_ROLES
    ):
        raise ForbiddenError("lease belongs to another user", code="forbidden")


async def _load_lease(
    service: LeaseService, credential_id: str, lease_id: str
) -> CredentialLease:
    lease = await service.repo.get(lease_id)
    if lease is None or lease.credential_id != credential_id:
        raise NotFound("credential lease not found")
    return lease


@router.get("/{credential_id}/leases")
async def list_leases(
    credential_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
):
    service = _lease_service(request)
    if service is None:
        return _unavailable("lease service")
    leases = await service.list_for_credential(credential_id)
    visible = [
        lease
        for lease in leases
        if principal.uid == lease.owner_uid
        or principal.role in PLATFORM_ADMIN_ROLES
    ]
    return json_response(
        ok([lease.model_dump(mode="json") for lease in visible])
    )


@router.post("/{credential_id}/leases/{lease_id}/renew")
async def renew_lease(
    credential_id: str,
    lease_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    service = _lease_service(request)
    if service is None:
        return _unavailable("lease service")
    lease = await _load_lease(service, credential_id, lease_id)
    _check_lease_owner(principal, lease)
    renewed = await service.renew(lease_id)
    return json_response(ok(renewed.model_dump(mode="json")))


@router.post("/leases/revoke-prefix")
async def revoke_lease_prefix(
    payload: RevokePrefixRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*ADMIN_ROLES))],
):
    service = _lease_service(request)
    if service is None:
        return _unavailable("lease service")
    if payload.owner_uid is None and payload.host is None:
        raise ValidationError("owner_uid or host is required")
    count = await service.revoke_prefix(
        owner_uid=payload.owner_uid,
        host=payload.host,
        reason=payload.reason,
        actor=principal.uid,
    )
    return json_response(
        ok(
            {
                "revoked": count,
                "owner_uid": payload.owner_uid,
                "host": payload.host,
            }
        )
    )


@router.post("/{credential_id}/approval")
async def credential_approval(
    credential_id: str,
    payload: ApprovalRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*WRITE_ROLES))],
):
    service = _approval_service(request)
    if service is None:
        return _unavailable("approval service")
    if payload.action == "request":
        if not payload.task_id or not payload.reason or payload.ttl_s is None:
            raise ValidationError("request requires task_id, reason and ttl_s")
        approval = await service.request(
            credential_id,
            task_id=payload.task_id,
            owner_uid=principal.uid,
            reason=payload.reason,
            ttl_s=payload.ttl_s,
        )
        if approval is None:
            return json_response(ok({"required": False}))
        return json_response(
            ok(approval.model_dump(mode="json")), status_code=201
        )
    if not payload.approval_id:
        raise ValidationError("approve/reject requires approval_id")
    if payload.action == "approve":
        approval = await service.approve(
            payload.approval_id,
            actor_uid=principal.uid,
            roles={principal.role},
        )
    else:
        approval = await service.reject(
            payload.approval_id,
            actor_uid=principal.uid,
            roles={principal.role},
        )
    return json_response(ok(approval.model_dump(mode="json")))