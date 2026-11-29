"""Platform-admin scheduling policy editor and pause/resume (E7a)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.deps import get_audit_service
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.audit_service import AuditService
from tidal.errors import Conflict
from tidal.scheduling_policy import (
    SchedulingPolicy,
    SchedulingPolicyDraft,
    VolumeControl,
    default_policy,
)

router = APIRouter(prefix="/admin", tags=["scheduling"])
POLICY_ID = "default"


class BandIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    weight: float = Field(gt=0.0)
    match: dict[str, Any] = Field(default_factory=dict)
    preempt_lower: bool = False


class TenantVolumeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    max_concurrent: int | None = Field(default=None, ge=0)
    rate: int | None = Field(
        default=None, ge=0, validation_alias=AliasChoices("rate", "rate_per_cycle")
    )


class VolumeIn(BaseModel):
    """Partial volume update; omitted keys inherit the current policy."""

    model_config = ConfigDict(extra="forbid")

    global_concurrency_cap: int = Field(default=10000, ge=0)
    admission_rate_per_cycle: int = Field(default=500, ge=0)
    cycle_interval_s: int = Field(default=5, gt=0)
    density_cap_per_node: int = Field(default=96, gt=0)
    batch_max: int = Field(default=500, ge=0)
    per_tenant_overrides: dict[str, TenantVolumeIn] = Field(default_factory=dict)
    global_paused: bool = False
    paused_tenants: list[str] = Field(default_factory=list)
    drain_on_pause: bool = False


class PolicyUpdateIn(BaseModel):
    """Full policy document accepted from the console; metadata is read-only."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1, max_length=64)
    priority_bands: list[BandIn] | None = None
    task_type_defaults: dict[str, int] | None = None
    bu_weights: dict[str, float] | None = None
    volume: VolumeIn | None = None
    mode: Literal["shadow", "enforce"] | None = None
    # Console round-trips the server document; ``version`` doubles as the
    # optimistic-concurrency fence when ``expected_version`` is absent.
    version: int | None = Field(default=None, ge=0)
    updated_by: str | None = Field(default=None, max_length=128)
    updated_at: datetime | None = None
    expected_version: int | None = Field(default=None, ge=0)


class PauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    global_: bool = Field(default=False, alias="global")
    tenant_id: str | None = Field(default=None, min_length=1, max_length=128)
    drain: bool = False

    @model_validator(mode="after")
    def _exactly_one_scope(self) -> PauseIn:
        if self.global_ == (self.tenant_id is not None):
            raise ValueError("provide exactly one of global or tenant_id")
        return self


def _store(request: Request) -> Any:
    store = getattr(request.app.state, "scheduling_policy_store", None)
    if store is None:  # pragma: no cover - create_app always installs one
        raise RuntimeError("scheduling policy store is not configured")
    return store


def _now(request: Request) -> datetime:
    return request.app.state.repos.clock()


async def _load_current(store: Any, now: datetime) -> SchedulingPolicy:
    policy = await store.load()
    if policy is None:
        return default_policy(now=now).model_copy(update={"version": 0})
    return policy


def _volume_from(current: VolumeControl, payload: VolumeIn | None) -> VolumeControl:
    if payload is None:
        return current
    provided = {
        name: getattr(payload, name) for name in payload.model_fields_set
    }
    if "per_tenant_overrides" in provided:
        provided["per_tenant_overrides"] = {
            key: value.model_dump()
            for key, value in payload.per_tenant_overrides.items()
        }
    merged = {**current.model_dump(mode="python"), **provided}
    return VolumeControl.model_validate(merged)


def _draft_from(
    current: SchedulingPolicy, payload: PolicyUpdateIn
) -> SchedulingPolicyDraft:
    updates: dict[str, Any] = {"volume": _volume_from(current.volume, payload.volume)}
    if payload.priority_bands is not None:
        updates["priority_bands"] = tuple(
            band.model_dump() for band in payload.priority_bands
        )
    if payload.task_type_defaults is not None:
        updates["task_type_defaults"] = dict(payload.task_type_defaults)
    if payload.bu_weights is not None:
        updates["bu_weights"] = dict(payload.bu_weights)
    if payload.mode is not None:
        updates["mode"] = payload.mode
    return SchedulingPolicyDraft(
        priority_bands=updates.get("priority_bands", current.priority_bands),
        task_type_defaults=updates.get(
            "task_type_defaults", dict(current.task_type_defaults)
        ),
        bu_weights=updates.get("bu_weights", dict(current.bu_weights)),
        volume=updates["volume"],
        mode=updates.get("mode", current.mode),
    )


def _apply(
    current: SchedulingPolicy, draft: SchedulingPolicyDraft, *, actor: str, now: datetime
) -> SchedulingPolicy:
    if current.version == 0:
        values = draft.model_dump()
        return SchedulingPolicy(
            **values, id=POLICY_ID, updated_by=actor, updated_at=now, version=1
        )
    return current.apply_draft(draft, actor=actor, now=now)


@router.get("/scheduling-policy")
async def get_scheduling_policy(
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
):
    policy = await _load_current(_store(request), _now(request))
    return json_response(ok(policy.model_dump(mode="json")))


@router.put("/scheduling-policy")
async def put_scheduling_policy(
    payload: PolicyUpdateIn,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    store = _store(request)
    now = _now(request)
    current = await _load_current(store, now)
    expected = (
        payload.expected_version
        if payload.expected_version is not None
        else payload.version
    )
    if expected is not None and expected != current.version:
        raise Conflict(
            f"expected policy version {expected}, current {current.version}"
        )
    draft = _draft_from(current, payload)
    updated = _apply(current, draft, actor=principal.uid, now=now)
    await store.save(updated)
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action="scheduling.policy.updated",
        resource_type="scheduling_policy",
        resource_id=updated.id,
        payload={
            "version": updated.version,
            "previous_version": current.version,
            "mode": updated.mode,
            "bands": [band.name for band in updated.priority_bands],
        },
        request_id=request.state.request_id,
    )
    return json_response(ok(updated.model_dump(mode="json")))


async def _pause_or_resume(
    request: Request,
    principal: Principal,
    audit: AuditService,
    payload: PauseIn,
    *,
    resume: bool,
) -> dict[str, Any]:
    store = _store(request)
    now = _now(request)
    current = await _load_current(store, now)
    volume = current.volume
    if resume:
        next_volume = volume.resume(tenant_id=payload.tenant_id)
    else:
        next_volume = volume.pause(tenant_id=payload.tenant_id, drain=payload.drain)
    updated = current.with_volume(next_volume, actor=principal.uid, now=now)
    await store.save(updated)
    action = "scheduling.resumed" if resume else "scheduling.paused"
    await audit.append(
        tenant_id=None,
        actor=principal.uid,
        action=action,
        resource_type="scheduling_policy",
        resource_id=updated.id,
        payload={
            "global": payload.global_,
            "tenant_id": payload.tenant_id,
            "drain": payload.drain,
            "version": updated.version,
        },
        request_id=request.state.request_id,
    )
    return json_response(
        ok(
            {
                "global_paused": updated.volume.global_paused,
                "paused_tenants": list(updated.volume.paused_tenants),
                "policy_version": updated.version,
            }
        )
    )


@router.post("/scheduling/pause")
async def pause_scheduling(
    payload: PauseIn,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    return await _pause_or_resume(
        request, principal, audit, payload, resume=False
    )


@router.post("/scheduling/resume")
async def resume_scheduling(
    payload: PauseIn,
    request: Request,
    principal: Annotated[Principal, Depends(require_roles("platform-admin"))],
    audit: Annotated[AuditService, Depends(get_audit_service)],
):
    return await _pause_or_resume(request, principal, audit, payload, resume=True)