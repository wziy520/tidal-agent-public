"""Internal distributor API (service-token protected, envelope responses).

Besides the legacy single-target endpoints this module exposes the multi-repo
plan API (spec 10 E4).  The distributor trusts the apiserver for identity, so
owner binding is carried in the body on create and in ``X-Tidal-Owner`` for
every subsequent action; a mismatch is always a 403.
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.distributor.batchspec import parse_batch_spec, parse_batch_spec_data
from services.distributor.changeset import ChangesetService
from services.distributor.config import DistributorSettings
from services.distributor.errors import ServiceUnavailable
from services.distributor.service import DistributorService
from tidal.changeset import BatchSpec, PlanState
from tidal.errors import AuthError, ForbiddenError


def ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": None}


async def _authorise(
    request: Request,
    settings: DistributorSettings,
    validator: Any | None = None,
) -> None:
    if validator is not None:
        await validator.validate(request.headers.get("authorization", ""))
        return
    expected = settings.service_token
    if not expected:
        raise ServiceUnavailable("distributor service token is not configured")
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise AuthError("missing service token")
    provided = header[len("bearer ") :].strip()
    if not provided or not hmac.compare_digest(
        provided.encode(), expected.encode()
    ):
        raise AuthError("invalid service token")


def _owner(request: Request) -> str:
    owner = request.headers.get("x-tidal-owner", "").strip()
    if not owner:
        raise ForbiddenError("owner binding header is required")
    return owner


def _changesets(service: ChangesetService | None) -> ChangesetService:
    if service is None:
        raise ServiceUnavailable("changeset service is not configured")
    return service


class SpecBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_uid: str = Field(min_length=1)
    spec_yaml: str | None = None
    spec: dict[str, Any] | None = None
    allowed_repos: list[str] | None = None

    @model_validator(mode="after")
    def _exactly_one_spec(self) -> SpecBody:
        if (self.spec_yaml is None) == (self.spec is None):
            raise ValueError("provide exactly one of spec or spec_yaml")
        return self


class PlanCreateIn(SpecBody):
    task_id: str = Field(min_length=1)


class BatchDistributeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: list[str] = Field(min_length=1, max_length=500)


def _spec_from(body: SpecBody, settings: DistributorSettings) -> BatchSpec:
    if body.spec_yaml is not None:
        return parse_batch_spec(
            body.spec_yaml,
            allowed_repos=body.allowed_repos,
            max_targets=settings.max_plan_targets,
        )
    return parse_batch_spec_data(
        body.spec or {},
        allowed_repos=body.allowed_repos,
        max_targets=settings.max_plan_targets,
    )


def build_router(
    service: DistributorService,
    settings: DistributorSettings,
    changesets: ChangesetService | None = None,
    *,
    validator: Any | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.post("/internal/v1/distribute/batch")
    async def distribute_batch(
        body: BatchDistributeIn, request: Request
    ) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        report = await service.distribute_many(list(body.task_ids))
        return ok(
            {
                "executed": list(report.executed),
                "deferred": list(report.deferred),
                "errors": [
                    {"record_id": record_id, "error": error}
                    for record_id, error in report.errors
                ],
            }
        )

    @router.post("/internal/v1/distribute/{task_id}")
    async def distribute(task_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        records = await service.distribute(task_id)
        return ok(
            {
                "task_id": task_id,
                "records": [record.model_dump(mode="json") for record in records],
            }
        )

    @router.post("/internal/v1/distributions/{record_id}/retry")
    async def retry(record_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        record = await service.retry(record_id)
        return ok(record.model_dump(mode="json"))

    @router.get("/internal/v1/tasks/{task_id}/distributions")
    async def list_records(task_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        records = await service.records(task_id)
        return ok([record.model_dump(mode="json") for record in records])

    # -- multi-repo distribution plans --------------------------------------
    @router.post("/api/v1/distribution-plans", status_code=201)
    async def create_plan(body: PlanCreateIn, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        task = await svc.load_task(body.task_id)
        spec = _spec_from(body, settings)
        plan = await svc.create_plan(
            task=task,
            owner_uid=body.owner_uid,
            spec=spec,
            allowed_repos=body.allowed_repos,
        )
        preview = None
        if plan.state in {PlanState.DRAFT, PlanState.PREVIEWED}:
            preview = await svc.preview(plan.plan_id, owner_uid=body.owner_uid)
            plan = await svc.get_plan(plan.plan_id, owner_uid=body.owner_uid)
        return ok(
            {
                "plan": plan.model_dump(mode="json"),
                "preview": preview.model_dump(mode="json") if preview else None,
            }
        )

    @router.post("/internal/v1/plans/{task_id}/preview")
    async def internal_preview(
        task_id: str, body: SpecBody, request: Request
    ) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        task = await svc.load_task(task_id)
        if task.owner_uid != body.owner_uid:
            raise ForbiddenError("owner does not own the task")
        spec = _spec_from(body, settings)
        plan = await svc.create_plan(
            task=task,
            owner_uid=body.owner_uid,
            spec=spec,
            allowed_repos=body.allowed_repos,
        )
        preview = await svc.preview(plan.plan_id, owner_uid=body.owner_uid)
        plan = await svc.get_plan(plan.plan_id, owner_uid=body.owner_uid)
        return ok(
            {
                "plan": plan.model_dump(mode="json"),
                "preview": preview.model_dump(mode="json"),
            }
        )

    @router.get("/api/v1/distribution-plans/{plan_id}")
    async def get_plan(plan_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        owner = _owner(request)
        plan = await svc.get_plan(plan_id, owner_uid=owner)
        rows = await svc.changesets(plan_id, owner_uid=owner)
        preview = svc.cached_preview(plan_id)
        return ok(
            {
                "plan": plan.model_dump(mode="json"),
                "changesets": [row.model_dump(mode="json") for row in rows],
                "preview": preview.model_dump(mode="json") if preview else None,
            }
        )

    @router.post("/api/v1/distribution-plans/{plan_id}/preview")
    async def preview_plan(plan_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        owner = _owner(request)
        preview = await svc.preview(plan_id, owner_uid=owner)
        plan = await svc.get_plan(plan_id, owner_uid=owner)
        return ok(
            {
                "plan": plan.model_dump(mode="json"),
                "preview": preview.model_dump(mode="json"),
            }
        )

    @router.post("/api/v1/distribution-plans/{plan_id}/execute")
    async def execute_plan(plan_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        report = await svc.execute(plan_id, owner_uid=_owner(request))
        return ok(
            {
                "plan": report.plan.model_dump(mode="json"),
                "changesets": [row.model_dump(mode="json") for row in report.changesets],
                "succeeded": report.succeeded,
                "failed": report.failed,
                "skipped": report.skipped,
            }
        )

    @router.post("/api/v1/distribution-plans/{plan_id}/cancel")
    async def cancel_plan(plan_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        plan = await svc.cancel(plan_id, owner_uid=_owner(request))
        return ok({"plan": plan.model_dump(mode="json")})

    @router.post("/api/v1/distribution-plans/{plan_id}/reconcile")
    async def reconcile_plan(plan_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        await svc.get_plan(plan_id, owner_uid=_owner(request))
        report = await svc.reconcile(plan_id)
        return ok(
            {
                "plan_id": report.plan_id,
                "checked": report.checked,
                "merged": report.merged,
                "closed": report.closed,
                "still_open": report.still_open,
                "errors": report.errors,
                "stale": report.stale,
                "changesets": [
                    row.model_dump(mode="json") for row in report.changesets
                ],
            }
        )

    @router.post("/api/v1/changesets/{changeset_id}/retry")
    async def retry_changeset(changeset_id: str, request: Request) -> dict[str, Any]:
        await _authorise(request, settings, validator)
        svc = _changesets(changesets)
        row = await svc.retry_changeset(changeset_id, owner_uid=_owner(request))
        return ok(row.model_dump(mode="json"))

    return router