"""SCIM 2.0 / HR lifecycle webhook (``POST /internal/v1/identity/events``).

IdP pushes are authenticated with a platform service token.  The payload is
normalised into :class:`LifecycleEvent`; the saga is idempotent on
``event_id`` and every step is audited by the saga itself.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import ok
from services.identity_sync.saga import LifecycleEvent, LifecycleSaga
from tidal.errors import UpstreamError, ValidationError

router = APIRouter(prefix="/internal/v1/identity", tags=["identity"])


def _saga(request: Request) -> LifecycleSaga:
    saga = getattr(request.app.state, "lifecycle_saga", None)
    if saga is None:
        raise UpstreamError("identity_sync_unavailable")
    return saga


@router.post("/events")
async def ingest_lifecycle_event(
    event: LifecycleEvent,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
) -> dict[str, Any]:
    del principal  # service token gate only; the actor is recorded by the saga
    result = await _saga(request).handle(event)
    return ok(result.model_dump(mode="json"))


@router.post("/reconcile")
async def reconcile_orphans(
    request: Request,
    body: dict[str, Any],
    principal: Annotated[Principal, Depends(require_service)],
) -> dict[str, Any]:
    del principal
    active = body.get("active_uids")
    if not isinstance(active, list) or not all(isinstance(uid, str) for uid in active):
        raise ValidationError("active_uids must be a list of user ids")
    results = await _saga(request).reconcile_orphans(frozenset(active))
    return ok([result.model_dump(mode="json") for result in results])


__all__ = ["router"]