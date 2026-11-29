"""Real-time scheduling volume view (E7a, Spec 12 §2/§4)."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from services.apiserver.auth.deps import require_roles
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok
from tidal.adapters._const import GLOBAL_DEPTH_KEY
from tidal.scheduling_policy import SchedulingPolicy, compute_slots
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

router = APIRouter(tags=["scheduling"])
READ_ROLES = ("tenant-admin", "platform-admin", "auditor")
TENANT_PAGE_SIZE = 200
MAX_TENANT_PAGES = 25


def _live_store(request: Request) -> Any:
    return getattr(request.app.state, "scheduling_live_store", None)


def _policy_store(request: Request) -> Any:
    return getattr(request.app.state, "scheduling_policy_store", None)


async def _load_policy(request: Request) -> SchedulingPolicy | None:
    store = _policy_store(request)
    if store is None:  # pragma: no cover - create_app always installs one
        return None
    try:
        return await store.load()
    except Exception:  # noqa: BLE001 - live view keeps serving PG counts
        logger.warning("scheduling policy read failed", exc_info=True)
        return None


async def _tenant_counts(request: Request) -> dict[str, int]:
    repos = request.app.state.repos
    counts: dict[str, int] = {}
    page = 1
    while page <= MAX_TENANT_PAGES:
        tenants, total = await repos.tenants.list(page, TENANT_PAGE_SIZE)
        for tenant in tenants:
            counts[tenant.id] = await repos.tasks.count_running(tenant.id)
        if not tenants or page * TENANT_PAGE_SIZE >= total:
            break
        page += 1
    return counts


async def _fallback_payload(
    request: Request, policy: SchedulingPolicy | None
) -> dict[str, Any]:
    repos = request.app.state.repos
    _running, running = await repos.tasks.list(None, TaskState.RUNNING, 1, 1)
    _admitted, admitted = await repos.tasks.list(None, TaskState.ADMITTED, 1, 1)
    depths = await repos.queue.depth()
    global_depth = depths.get(
        GLOBAL_DEPTH_KEY,
        sum(value for key, value in depths.items() if key != GLOBAL_DEPTH_KEY),
    )
    per_tenant = await _tenant_counts(request)
    available = 0
    if policy is not None:
        # Capacity/headroom are scheduler-owned; without the snapshot we can
        # still report a hard zero when globally paused, else stay unknown.
        available = compute_slots(
            policy.volume, headroom_slots=0, active=running + admitted
        ).slots
    return {
        "ts": request.app.state.repos.clock().isoformat(),
        "phase": "unknown",
        "window_open": False,
        "running": int(running),
        "admitted": int(admitted),
        "queue_depth": int(global_depth),
        "depths": {key: int(value) for key, value in depths.items()},
        "headroom": 0.0,
        "capacity_slots": 0,
        "available_slots": available,
        "per_tenant_running": per_tenant,
        "paused": bool(policy and policy.volume.global_paused),
        "paused_tenants": list(policy.volume.paused_tenants) if policy else [],
        "policy_version": 0 if policy is None else policy.version,
    }


def _scope_tenant(payload: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    per_tenant = payload.get("per_tenant_running") or {}
    depths = payload.get("depths") or {}
    scoped = dict(payload)
    scoped["per_tenant_running"] = {tenant_id: int(per_tenant.get(tenant_id, 0))}
    scoped["running"] = int(per_tenant.get(tenant_id, 0))
    scoped["queue_depth"] = int(depths.get(tenant_id, 0))
    return scoped


@router.get("/scheduling/live")
async def scheduling_live(
    request: Request,
    principal: Annotated[Principal, Depends(require_roles(*READ_ROLES))],
):
    policy = await _load_policy(request)
    snapshot = None
    store = _live_store(request)
    if store is not None:
        try:
            snapshot = await store.read()
        except Exception:  # noqa: BLE001 - live view falls back to PG counts
            logger.warning("live snapshot read failed", exc_info=True)
            snapshot = None
    if snapshot is not None:
        payload = {**snapshot, "source": "scheduler"}
        if "paused" not in payload:
            payload["paused"] = bool(policy and policy.volume.global_paused)
        if "paused_tenants" not in payload:
            payload["paused_tenants"] = (
                list(policy.volume.paused_tenants) if policy else []
            )
        if "policy_version" not in payload:
            payload["policy_version"] = 0 if policy is None else policy.version
    else:
        payload = {**await _fallback_payload(request, policy), "source": "pg"}
    if principal.role == "tenant-admin":
        payload = _scope_tenant(payload, principal.tenant_id)
    return json_response(ok(payload))