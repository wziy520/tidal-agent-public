"""Minimal SCIM 2.0 ingress for enterprise IdPs (D5).

The internal lifecycle endpoint (``/internal/v1/identity/events``) speaks the
platform's own event schema.  Enterprise IdPs (SAP SF, Workday, 北森, midPoint)
speak SCIM 2.0 (RFC 7643/7644) instead.  This router is the adapter:

* ``GET /scim/v2/Users`` implements the ``userName eq`` filter and
  ``startIndex``/``count`` pagination over the org directory;
* ``POST /scim/v2/Users``, ``PATCH /Users/{id}`` and ``DELETE /Users/{id}``
  translate into the idempotent lifecycle saga (onboard/transfer/offboard);
* service tokens only, a per-client fixed-window rate limit, and
  ``Idempotency-Key`` replay protection (same payload replays, a different
  payload under the same key is a 409).

Responses use the native SCIM schema: ``/scim`` bypasses the platform
envelope in the response middleware.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response
from services.identity_sync.saga import (
    LifecycleEvent,
    LifecycleEventKind,
    SagaResult,
)
from tidal.adapters.scim import ScimGroup, ScimSharedState
from tidal.errors import Conflict, NotFound, QuotaExceeded, ValidationError

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
TIDAL_EXTENSION = "urn:tidal:params:scim:schemas:extension:2.0:User"
IDEMPOTENCY_HEADER = "idempotency-key"
SHARED_BACKEND_ENV = "TIDAL_SCIM_SHARED_BACKEND"
_FILTER = re.compile(r'^\s*userName\s+eq\s+"([^"]+)"\s*$', re.IGNORECASE)
_GROUP_FILTER = re.compile(
    r'^\s*displayName\s+eq\s+"([^"]+)"\s*$', re.IGNORECASE
)

router = APIRouter(prefix="/scim/v2", tags=["scim"])


class ScimUserCreate(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    user_name: str = Field(alias="userName", min_length=1, max_length=128)
    external_id: str | None = Field(default=None, alias="externalId", max_length=256)
    active: bool = True
    title: str = Field(default="", max_length=200)
    employment_type: Literal["full_time", "contractor", "intern"] = "full_time"
    org_unit_id: str | None = Field(default=None, alias="orgUnitId", max_length=128)
    extension: dict[str, Any] | None = Field(default=None, alias=TIDAL_EXTENSION)

    def resolved_org_unit(self) -> str | None:
        if self.org_unit_id:
            return self.org_unit_id
        if isinstance(self.extension, dict):
            value = self.extension.get("orgUnitId")
            if isinstance(value, str) and value:
                return value
        return None


class ScimPatchOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    op: Literal["add", "replace", "remove"]
    path: str | None = Field(default=None, max_length=256)
    value: Any = None


class ScimPatchRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    operations: list[ScimPatchOperation] = Field(alias="Operations", min_length=1)


def _directory(request: Request) -> Any:
    directory = getattr(request.app.state, "org_directory", None)
    if directory is None:  # pragma: no cover - create_app always installs one
        raise ValidationError("org directory is not configured")
    return directory


def _saga(request: Request) -> Any:
    saga = getattr(request.app.state, "lifecycle_saga", None)
    if saga is None:  # pragma: no cover - create_app always installs one
        raise ValidationError("identity saga is not configured")
    return saga


def _shared(request: Request) -> ScimSharedState:
    """Return the shared SCIM state (Redis when configured, memory in dev).

    Tests and deployments inject a Redis client on ``app.state.redis``.  A
    deployment can also opt in via ``TIDAL_SCIM_SHARED_BACKEND=redis`` so
    idempotency and rate limits are enforced across replicas.
    """

    state = getattr(request.app.state, "scim_shared", None)
    if state is not None:
        return state
    redis = getattr(request.app.state, "redis", None)
    settings = request.app.state.settings
    if redis is None and os.environ.get(SHARED_BACKEND_ENV, "").lower() == "redis":
        from redis import asyncio as redis_asyncio

        redis = redis_asyncio.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        request.app.state.redis = redis
    per_minute = settings.scim_rate_limit_rpm
    repos = getattr(request.app.state, "repos", None)
    groups = getattr(repos, "scim_groups", None)
    state = (
        ScimSharedState.redis(redis, per_minute=per_minute, groups=groups)
        if redis is not None
        else ScimSharedState.memory(per_minute=per_minute, groups=groups)
    )
    request.app.state.scim_shared = state
    return state


def _transaction(request: Request):
    """Group writes join the RepoBundle transaction (PG in production)."""

    return request.app.state.repos.transaction()


def _now(request: Request) -> datetime:
    return request.app.state.repos.clock()


async def _check_limit(request: Request, principal: Principal) -> None:
    if not await _shared(request).limiter.hit(principal.uid, _now(request)):
        raise QuotaExceeded("SCIM rate limit exceeded", code="rate_limited")


def _scim_error(status: int, detail: str, scim_type: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {
        "schemas": [ERROR_SCHEMA],
        "detail": detail,
        "status": str(status),
    }
    if scim_type is not None:
        body["scimType"] = scim_type
    headers = {"Retry-After": "60"} if status == 429 else None
    return JSONResponse(status_code=status, content=body, headers=headers)


def _user_doc(membership: Any, unit: Any) -> dict[str, Any]:
    return {
        "schemas": [USER_SCHEMA],
        "id": membership.uid,
        "userName": membership.uid,
        "active": membership.status == "active",
        "title": membership.title,
        "name": {"formatted": membership.uid},
        "meta": {
            "resourceType": "User",
            "location": f"/scim/v2/Users/{membership.uid}",
        },
        TIDAL_EXTENSION: {
            "orgUnitId": membership.org_unit_id,
            "orgUnitPath": unit.path if unit is not None else None,
            "employmentType": membership.employment_type,
        },
    }


async def _doc_for(request: Request, uid: str) -> dict[str, Any]:
    directory = _directory(request)
    membership = await directory.by_uid(uid)
    if membership is None:
        raise NotFound(f"membership not found: {uid}")
    unit = await directory.get(membership.org_unit_id)
    return _user_doc(membership, unit)


def _actor(request: Request) -> str:
    principal = getattr(request.state, "principal", None)
    return getattr(principal, "uid", "") or "scim"


def _scoped_event_id(request: Request, suffix: str) -> str:
    return f"scim:{_actor(request)}:{suffix}"


async def _event_id(
    request: Request, prefix: str, uid: str, payload: Any
) -> tuple[str, str | None]:
    key = request.headers.get(IDEMPOTENCY_HEADER)
    await _shared(request).idempotency.check(_actor(request), key, payload)
    if key:
        return _scoped_event_id(request, key), key
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:16]
    return _scoped_event_id(request, f"{prefix}-{uid}-{digest}"), key


def _event(
    event_id: str,
    kind: LifecycleEventKind,
    uid: str,
    now: datetime,
    *,
    org_unit_id: str | None = None,
    title: str = "",
    employment_type: str = "full_time",
    reason: str = "",
) -> LifecycleEvent:
    return LifecycleEvent(
        event_id=event_id,
        kind=kind,
        uid=uid,
        occurred_at=now,
        org_unit_id=org_unit_id,
        title=title,
        employment_type=employment_type,
        reason=reason,
    )


def _result_meta(result: SagaResult) -> dict[str, Any]:
    return {
        "tidalStatus": result.status.value,
        "steps": list(result.steps),
        "leasesRevoked": result.leases_revoked,
        "grantsRevoked": result.grants_revoked,
    }


async def _handle_and_doc(
    request: Request, event: LifecycleEvent
) -> tuple[SagaResult, dict[str, Any]]:
    result = await _saga(request).handle(event)
    doc = await _doc_for(request, event.uid)
    doc["meta"].update(_result_meta(result))
    return result, doc


@router.get("/ServiceProviderConfig")
async def service_provider_config(
    principal: Annotated[Principal, Depends(require_service)],
) -> JSONResponse:
    del principal
    return json_response(
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
            "patch": {"supported": True},
            "bulk": {"supported": False},
            "groups": {"supported": True},
            "filter": {"supported": True, "maxResults": 200},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "Bearer",
                    "description": "Platform service token",
                }
            ],
        }
    )


@router.get("/Users")
async def list_users(
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
    filter_: Annotated[str | None, Query(alias="filter")] = None,
    start_index: Annotated[int, Query(alias="startIndex", ge=1)] = 1,
    count: Annotated[int | None, Query(ge=0)] = None,
):
    await _check_limit(request, principal)
    directory = _directory(request)
    memberships = list(await directory.list_memberships())
    if filter_ is not None:
        match = _FILTER.fullmatch(filter_)
        if match is None:
            return _scim_error(
                400, "only 'userName eq \"...\"' is supported", "invalidFilter"
            )
        wanted = match.group(1)
        memberships = [item for item in memberships if item.uid == wanted]
    memberships.sort(key=lambda item: item.uid)
    page_max = request.app.state.settings.scim_page_max
    page_size = page_max if count is None else min(count, page_max)
    total = len(memberships)
    start = start_index - 1
    page = memberships[start : start + page_size]
    resources = []
    for membership in page:
        unit = await directory.get(membership.org_unit_id)
        resources.append(_user_doc(membership, unit))
    return json_response(
        {
            "schemas": [LIST_SCHEMA],
            "totalResults": total,
            "startIndex": start_index,
            "itemsPerPage": len(resources),
            "Resources": resources,
        }
    )


@router.get("/Users/{uid}")
async def get_user(
    uid: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    return json_response(await _doc_for(request, uid))


@router.post("/Users", status_code=201)
async def create_user(
    payload: ScimUserCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    if not payload.active:
        raise ValidationError("cannot create an inactive SCIM user")
    org_unit_id = payload.resolved_org_unit()
    if org_unit_id is None:
        raise ValidationError("orgUnitId is required to onboard a user")
    event_id, _key = await _event_id(
        request, "scim-onboard", payload.user_name, payload.model_dump(mode="json")
    )
    now = _now(request)
    event = _event(
        event_id,
        LifecycleEventKind.ONBOARD,
        payload.user_name,
        now,
        org_unit_id=org_unit_id,
        title=payload.title,
        employment_type=payload.employment_type,
    )
    result, doc = await _handle_and_doc(request, event)
    return json_response(doc, status_code=200 if result.status.value == "replayed" else 201)


def _patch_effects(
    operations: list[ScimPatchOperation],
) -> dict[str, Any]:
    effects: dict[str, Any] = {}
    for operation in operations:
        path = (operation.path or "").strip()
        if path == "active":
            effects["active"] = bool(operation.value)
        elif path == "title":
            effects["title"] = str(operation.value or "")
        elif path in {"orgUnitId", f"{TIDAL_EXTENSION}:orgUnitId"}:
            effects["org_unit_id"] = str(operation.value or "")
        elif operation.path is None and isinstance(operation.value, dict):
            for key in ("active", "title", "orgUnitId"):
                if key in operation.value:
                    effects[key if key != "orgUnitId" else "org_unit_id"] = (
                        operation.value[key]
                    )
        else:
            raise ValidationError(f"unsupported SCIM patch path: {path or '<none>'}")
    return effects


@router.patch("/Users/{uid}")
async def patch_user(
    uid: str,
    payload: ScimPatchRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    effects = _patch_effects(payload.operations)
    if not effects:
        raise ValidationError("SCIM patch has no supported operations")
    await _event_id(request, "scim-patch", uid, payload.model_dump(mode="json"))
    key = request.headers.get(IDEMPOTENCY_HEADER)
    digest = hashlib.sha256(
        json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()[:16]
    event_id = _scoped_event_id(
        request, key or f"scim-patch-{uid}-{digest}"
    )
    now = _now(request)
    active = effects.get("active")
    if active is False:
        event = _event(
            event_id, LifecycleEventKind.OFFBOARD, uid, now, reason="scim:active=false"
        )
    else:
        event = _event(
            event_id,
            LifecycleEventKind.TRANSFER
            if active is None
            else LifecycleEventKind.ONBOARD,
            uid,
            now,
            org_unit_id=effects.get("org_unit_id"),
            title=str(effects.get("title", "")),
        )
    _result, doc = await _handle_and_doc(request, event)
    return json_response(doc, status_code=200)


@router.delete("/Users/{uid}", status_code=204)
async def delete_user(
    uid: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    await _event_id(request, "scim-delete", uid, {"uid": uid})
    key = request.headers.get(IDEMPOTENCY_HEADER)
    event_id = _scoped_event_id(request, key or f"scim-delete-{uid}")
    await _saga(request).handle(
        _event(
            event_id,
            LifecycleEventKind.OFFBOARD,
            uid,
            _now(request),
            reason="scim:delete",
        )
    )
    return Response(status_code=204)

# --- Groups (RFC 7643 core Group schema) ----------------------------------


class ScimGroupMember(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    value: str = Field(min_length=1, max_length=128)
    display: str | None = Field(default=None, max_length=200)
    ref: str | None = Field(default=None, alias="$ref", max_length=512)


class ScimGroupCreate(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    display_name: str = Field(alias="displayName", min_length=1, max_length=200)
    external_id: str | None = Field(default=None, alias="externalId", max_length=256)
    members: list[ScimGroupMember] = Field(default_factory=list, max_length=5000)


class ScimGroupReplace(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    display_name: str = Field(alias="displayName", min_length=1, max_length=200)
    external_id: str | None = Field(default=None, alias="externalId", max_length=256)
    members: list[ScimGroupMember] = Field(default_factory=list, max_length=5000)


def _group_doc(group: ScimGroup) -> dict[str, Any]:
    return {
        "schemas": [GROUP_SCHEMA],
        "id": group.group_id,
        "displayName": group.display_name,
        "externalId": group.external_id,
        "members": [
            {
                "value": uid,
                "display": uid,
                "$ref": f"/scim/v2/Users/{uid}",
            }
            for uid in group.members
        ],
        "meta": {
            "resourceType": "Group",
            "location": f"/scim/v2/Groups/{group.group_id}",
            "created": group.created_at.isoformat(),
            "lastModified": group.updated_at.isoformat(),
        },
    }


async def _require_members(request: Request, members: list[ScimGroupMember]) -> tuple[str, ...]:
    directory = _directory(request)
    ordered: list[str] = []
    for member in members:
        uid = member.value
        if uid in ordered:
            continue
        membership = await directory.by_uid(uid)
        if membership is None:
            raise ValidationError(f"group member is not a known user: {uid}")
        if membership.status != "active":
            raise ValidationError(f"group member is not active: {uid}")
        ordered.append(uid)
    return tuple(ordered)


def _group_id(request: Request, key: str | None, display_name: str) -> str:
    if key:
        material = f"{_actor(request)}|{key}".encode()
        return "sg-" + hashlib.sha256(material).hexdigest()[:24]
    return "sg-" + uuid.uuid4().hex[:24]


async def _group_by_id(request: Request, group_id: str) -> ScimGroup:
    group = await _shared(request).groups.get(group_id)
    if group is None:
        raise NotFound(f"group not found: {group_id}")
    return group


def _group_effects(operations: list[ScimPatchOperation]) -> dict[str, Any]:
    effects: dict[str, Any] = {}
    member_ops: list[tuple[str, list[str]]] = []
    for operation in operations:
        path = (operation.path or "").strip()
        if path.lower() == "displayname":
            effects["display_name"] = str(operation.value or "")
        elif path.lower() == "externalid":
            effects["external_id"] = str(operation.value or "")
        elif path.lower().startswith("members"):
            member_ops.append((operation.op, _member_values(operation.value)))
        elif operation.path is None and isinstance(operation.value, dict):
            for key, value in operation.value.items():
                lowered = key.lower()
                if lowered == "displayname":
                    effects["display_name"] = str(value or "")
                elif lowered == "externalid":
                    effects["external_id"] = str(value or "")
                elif lowered == "members":
                    member_ops.append((operation.op, _member_values(value)))
        else:
            raise ValidationError(f"unsupported SCIM patch path: {path or '<none>'}")
    if member_ops:
        effects["member_ops"] = member_ops
    return effects


def _member_values(value: Any) -> list[str]:
    if value is None:
        return []
    rows = value if isinstance(value, list) else [value]
    result: list[str] = []
    for row in rows:
        if isinstance(row, str):
            result.append(row)
        elif isinstance(row, dict) and isinstance(row.get("value"), str):
            result.append(row["value"])
        else:
            raise ValidationError("group members must be user ids or {value} objects")
    return result


@router.get("/Groups")
async def list_groups(
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
    filter_: Annotated[str | None, Query(alias="filter")] = None,
    start_index: Annotated[int, Query(alias="startIndex", ge=1)] = 1,
    count: Annotated[int | None, Query(ge=0)] = None,
):
    await _check_limit(request, principal)
    groups = await _shared(request).groups.list_all()
    if filter_ is not None:
        match = _GROUP_FILTER.fullmatch(filter_)
        if match is None:
            return _scim_error(
                400, "only 'displayName eq \"...\"' is supported", "invalidFilter"
            )
        wanted = match.group(1)
        groups = [group for group in groups if group.display_name == wanted]
    page_max = request.app.state.settings.scim_page_max
    page_size = page_max if count is None else min(count, page_max)
    total = len(groups)
    start = start_index - 1
    page = groups[start : start + page_size]
    return json_response(
        {
            "schemas": [LIST_SCHEMA],
            "totalResults": total,
            "startIndex": start_index,
            "itemsPerPage": len(page),
            "Resources": [_group_doc(group) for group in page],
        }
    )


@router.get("/Groups/{group_id}")
async def get_group(
    group_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    group = await _shared(request).groups.get(group_id)
    if group is None:
        return _scim_error(404, f"group not found: {group_id}")
    return json_response(_group_doc(group))


@router.post("/Groups", status_code=201)
async def create_group(
    payload: ScimGroupCreate,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    raw = payload.model_dump(mode="json")
    key = request.headers.get(IDEMPOTENCY_HEADER)
    await _shared(request).idempotency.check(_actor(request), key, raw)
    group_id = _group_id(request, key, payload.display_name)
    store = _shared(request).groups
    existing = await store.get(group_id)
    if existing is not None:
        return json_response(_group_doc(existing), status_code=200)
    same_name = await store.by_display_name(payload.display_name)
    if same_name is not None and same_name.group_id != group_id:
        raise Conflict("group displayName is already in use")
    members = await _require_members(request, payload.members)
    now = _now(request)
    group = ScimGroup(
        group_id=group_id,
        display_name=payload.display_name,
        members=members,
        external_id=payload.external_id,
        created_at=now,
        updated_at=now,
    )
    async with _transaction(request):
        saved = await store.save(group)
    return json_response(_group_doc(saved), status_code=201)


@router.put("/Groups/{group_id}")
async def replace_group(
    group_id: str,
    payload: ScimGroupReplace,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    store = _shared(request).groups
    current = await _group_by_id(request, group_id)
    await _shared(request).idempotency.check(
        _actor(request),
        request.headers.get(IDEMPOTENCY_HEADER),
        {"group_id": group_id, **payload.model_dump(mode="json")},
    )
    same_name = await store.by_display_name(payload.display_name)
    if same_name is not None and same_name.group_id != group_id:
        raise Conflict("group displayName is already in use")
    members = await _require_members(request, payload.members)
    updated = current.model_copy(
        update={
            "display_name": payload.display_name,
            "members": members,
            "external_id": payload.external_id,
            "updated_at": _now(request),
        }
    )
    async with _transaction(request):
        saved = await store.save(updated)
    return json_response(_group_doc(saved))


@router.patch("/Groups/{group_id}")
async def patch_group(
    group_id: str,
    payload: ScimPatchRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    store = _shared(request).groups
    current = await _group_by_id(request, group_id)
    effects = _group_effects(payload.operations)
    if not effects:
        raise ValidationError("SCIM group patch has no supported operations")
    await _shared(request).idempotency.check(
        _actor(request),
        request.headers.get(IDEMPOTENCY_HEADER),
        {"group_id": group_id, **payload.model_dump(mode="json")},
    )
    display_name = effects.get("display_name", current.display_name)
    if display_name != current.display_name:
        same_name = await store.by_display_name(display_name)
        if same_name is not None and same_name.group_id != group_id:
            raise Conflict("group displayName is already in use")
    members = current.members
    for operation, values in effects.get("member_ops", ()):
        if operation == "remove":
            # Removal must work even after the user was terminated/deleted.
            removed = set(values)
            members = tuple(uid for uid in members if uid not in removed)
            continue
        validated = await _require_members(
            request, [ScimGroupMember(value=uid) for uid in values]
        )
        members = (
            tuple(dict.fromkeys((*members, *validated)))
            if operation == "add"
            else validated
        )
    updated = current.model_copy(
        update={
            "display_name": display_name,
            "members": members,
            "external_id": effects.get("external_id", current.external_id),
            "updated_at": _now(request),
        }
    )
    async with _transaction(request):
        saved = await store.save(updated)
    return json_response(_group_doc(saved))


@router.delete("/Groups/{group_id}", status_code=204)
async def delete_group(
    group_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(require_service)],
):
    await _check_limit(request, principal)
    await _shared(request).idempotency.check(
        _actor(request),
        request.headers.get(IDEMPOTENCY_HEADER),
        {"group_id": group_id},
    )
    async with _transaction(request):
        await _shared(request).groups.delete(group_id)
    return Response(status_code=204)
