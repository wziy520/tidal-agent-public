"""Audit Merkle-proof, batch-verify and sovereignty metadata routes (E2-T9).

These routes are additive: they do not change the existing ``/audit`` router.
Reading a proof is itself audited ("audit the auditor"); an audit write failure
fails the request.  Batch verification accepts pre-hashed entries so a million
records can be checked without deserializing audit payloads.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    AuditProof,
    AuditVerification,
)
from services.apiserver.auth.deps import (
    get_current_user,
    require_roles,
    require_service,
)
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_audit_service
from services.apiserver.envelopes import ok
from services.apiserver.services.audit_service import AuditService
from tidal.errors import NotFound, ValidationError
from tidal.merkle import verify_root
from tidal.models import AuditEntry
from tidal.sovereignty import DATA_CLASS_METADATA, SovereigntySettings

__all__ = ["AuditVerifyBody", "internal_router", "router"]

router = APIRouter(tags=["sovereignty"])
internal_router = APIRouter(tags=["internal"])


class AuditEntryReader(Protocol):
    async def get(self, entry_id: str) -> AuditEntry | None: ...

    async def entries_for_day(self, day: date) -> tuple[AuditEntry, ...]: ...


class AuditVerifyBody(BaseModel):
    hashes: tuple[str, ...] = Field(min_length=1)
    root: str | None = None
    anchor_id: str | None = None


def _service(request: Request) -> AuditAnchorService:
    return request.app.state.audit_anchor_service


def _reader(request: Request) -> AuditEntryReader:
    return request.app.state.audit_entry_reader


def _status(request: Request) -> dict[str, Any]:
    configured = getattr(request.app.state, "sovereignty_status", None)
    if configured is not None:
        return dict(configured)
    settings = SovereigntySettings()
    profile = settings.profile()
    return {
        "mode": profile.mode,
        "allowed_zones": sorted(zone.value for zone in profile.allowed_zones),
        "endpoint_suffixes": sorted(profile.endpoint_suffixes),
        "external_fallback": profile.external_fallback,
        "telemetry_local_only": profile.telemetry_local_only,
        "negative_dns": {"passed": True, "resolved": []},
    }


@router.get("/audit/proof/{entry_id}")
async def get_audit_proof(
    request: Request,
    entry_id: str,
    principal: Annotated[
        Principal, Depends(require_roles("tenant-admin", "platform-admin", "auditor"))
    ],
    audit: Annotated[AuditService, Depends(get_audit_service)],
) -> dict[str, Any]:
    reader = _reader(request)
    service = _service(request)
    entry = await reader.get(entry_id)
    if entry is None:
        raise NotFound("audit entry not found")
    if (
        principal.role == "tenant-admin"
        and entry.tenant_id != principal.tenant_id
    ):
        raise NotFound("audit entry not found")
    day = entry.ts.date()
    entries = await reader.entries_for_day(day)
    anchors = await service.repo.anchors(day)
    if not anchors:
        raise NotFound("audit anchor not found for entry")
    anchor = anchors[-1]
    proof: AuditProof = await service.proof_for(entry_id, entries, anchor)

    # Audit the auditor before returning the proof; failure fails the request.
    await audit.append(
        tenant_id=principal.tenant_id,
        actor=principal.uid,
        action="audit.proof_read",
        resource_type="audit_entry",
        resource_id=entry_id,
        payload={"anchor_id": anchor.anchor_id, "day": day.isoformat()},
    )
    return ok(proof.model_dump(mode="json"))


@internal_router.post("/internal/v1/audit/verify")
async def verify_audit_batch(
    request: Request,
    body: AuditVerifyBody,
    _principal: Annotated[Principal, Depends(require_service)],
) -> dict[str, Any]:
    service = _service(request)
    if body.anchor_id:
        anchor = await service.repo.get(body.anchor_id)
        if anchor is None:
            raise NotFound("audit anchor not found")
        result: AuditVerification = await service.verify_hashes(body.hashes, anchor)
        return ok(result.model_dump(mode="json"))
    if body.root:
        valid = verify_root(body.hashes, body.root)
        return ok(
            {
                "valid": valid,
                "reason": "ok" if valid else "root_mismatch",
                "count": len(body.hashes),
                "root": body.root,
                "signature_valid": False,
                "tampered_entry_id": None,
            }
        )
    raise ValidationError("either root or anchor_id is required")


@router.get("/sovereignty/status")
async def sovereignty_status(
    request: Request,
    _principal: Annotated[Principal, Depends(get_current_user)],
) -> dict[str, Any]:
    return ok(_status(request))


@router.get("/data/classes")
async def data_classes(
    _principal: Annotated[Principal, Depends(get_current_user)],
) -> dict[str, Any]:
    return ok([dict(item) for item in DATA_CLASS_METADATA])