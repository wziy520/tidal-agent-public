"""Policy decision proxy and self-service explain API (E1-T10)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from services.apiserver.auth.deps import get_current_user, require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.authz_dep import (
    get_org_directory,
    get_policy_client,
    resolve_subject,
)
from services.apiserver.deps import get_repos
from services.apiserver.envelopes import error_response, ok
from services.apiserver.repository.protocols import RepoBundle
from tidal.authz import (
    ActionAttributes,
    ContextAttributes,
    DecisionRequest,
    PolicyUnavailableError,
    ResourceAttributes,
)
from tidal.principal import build_principal

router = APIRouter(tags=["policy"])
ReposDep = Annotated[RepoBundle, Depends(get_repos)]


class ExplainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource: ResourceAttributes
    action: ActionAttributes
    context: ContextAttributes | None = None


@router.post("/internal/v1/policy/decide")
async def decide(
    payload: DecisionRequest,
    _: Annotated[Principal, Depends(require_service)],
    request: Request,
):
    client = get_policy_client(request)
    if client is None:
        return _unavailable()
    try:
        decision = await client.decide(payload)
    except PolicyUnavailableError:
        return _unavailable()
    return ok(decision.model_dump(mode="json"))


@router.post("/api/v1/policy/explain")
async def explain(
    payload: ExplainRequest,
    principal: Annotated[Principal, Depends(get_current_user)],
    request: Request,
    repos: ReposDep,
):
    client = get_policy_client(request)
    if client is None:
        return _unavailable()
    now = repos.clock()
    subject = build_principal(uid=principal.uid, now=now, role=principal.role)
    directory = get_org_directory(request)
    if directory is not None:
        subject = await resolve_subject(principal, directory=directory, now=now)
    decision_request = DecisionRequest(
        request_id=uuid.uuid4().hex,
        operation=payload.action.operation,
        subject=subject,
        resource=payload.resource,
        action=payload.action,
        context=payload.context
        or ContextAttributes(window_open=True, headroom=1.0, request_ts=now),
    )
    try:
        explanation = await client.explain(decision_request)
    except PolicyUnavailableError:
        return _unavailable()
    return ok(explanation.model_dump(mode="json"))


def _unavailable():
    return error_response(
        "policy_unavailable", "policy engine unavailable", status_code=503
    )