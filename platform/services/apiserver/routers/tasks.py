"""Task submission, listing, detail and cancellation."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from services.apiserver.auth.deps import (
    get_current_user,
    require_roles,
    require_tenant_scope,
    resolve_read_tenant,
)
from services.apiserver.auth.jwt import Principal
from services.apiserver.authz_dep import (
    SubmissionPolicyGuard,
    enforce_submission_policy,
    get_submission_guard,
    policy_error_code,
)
from services.apiserver.deps import get_repos, get_task_service
from services.apiserver.envelopes import (
    error_response,
    json_response,
    ok,
    paginated_response,
)
from services.apiserver.schemas.tasks import TaskSubmitRequest, task_to_read
from services.apiserver.services.task_inspection import TaskInspectionService
from services.apiserver.services.task_service import TaskService
from tidal.models import TaskType
from tidal.statemachine import TaskState

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _inspection(request: Request) -> TaskInspectionService:
    return request.app.state.task_inspection_service


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=500)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _pep1_denial(
    *,
    guard: SubmissionPolicyGuard | None,
    request: Request,
    principal: Principal,
    payload: TaskSubmitRequest,
    tenant_id: str,
):
    """Run PEP-1 before any task row is written; return a 403 envelope on deny."""

    if guard is None:
        return None
    repos = get_repos(request)
    tenant = await repos.tenants.get(tenant_id)
    if tenant is None:
        return None
    decision = await enforce_submission_policy(
        guard,
        principal=principal,
        payload=payload,
        tenant=tenant,
        now=repos.clock(),
        request_id=request.state.request_id,
    )
    if decision is None:
        return None
    return error_response(
        policy_error_code(decision),
        decision.reason,
        status_code=403,
        details=[
            {
                "policy_id": decision.policy_id,
                "policy_version": decision.policy_version,
                "hard_deny": decision.hard_deny,
            }
        ],
    )


@router.post(
    "",
    status_code=201,
    summary="Submit a task",
    description=(
        "Creates a task in QUEUED state after quota, policy (PEP-1), "
        "distribution and MCP tool validation. Supports an optional "
        "`Idempotency-Key` header for safe retries."
    ),
)
async def submit_task(
    payload: TaskSubmitRequest,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("employee", "tenant-admin", "platform-admin"))
    ],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    service: Annotated[TaskService, Depends(get_task_service)],
    guard: Annotated[
        SubmissionPolicyGuard | None, Depends(get_submission_guard)
    ] = None,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key")
    ] = None,
):
    denied = await _pep1_denial(
        guard=guard,
        request=request,
        principal=principal,
        payload=payload,
        tenant_id=tenant_id,
    )
    if denied is not None:
        return denied
    result = await service.submit(
        principal=principal,
        request=payload,
        tenant_id=tenant_id,
        idempotency_key=idempotency_key,
        request_id=request.state.request_id,
        ip=_client_ip(request),
    )
    headers = {}
    if result.replayed:
        headers["Idempotent-Replayed"] = "true"
    if result.quota_state:
        headers["X-Tidal-Quota-State"] = result.quota_state
    if result.batch_id is not None:
        body = ok(
            {
                "batch_id": result.batch_id,
                "batch_size": len(result.tasks),
                "tasks": [
                    task_to_read(task).model_dump(mode="json")
                    for task in result.tasks
                ],
            }
        )
    else:
        body = ok(
            task_to_read(result.task, result.queue_position).model_dump(mode="json")
        )
    return json_response(
        body,
        status_code=200 if result.replayed else 201,
        headers=headers,
    )


@router.get(
    "",
    summary="List tasks",
    description="Lists tasks visible to the caller with state/type filters and pagination.",
)
async def list_tasks(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
    service: Annotated[TaskService, Depends(get_task_service)],
    state: Annotated[TaskState | None, Query()] = None,
    task_type: Annotated[TaskType | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
):
    rows, total = await service.list_tasks(
        principal=principal,
        tenant_id=tenant_id,
        state=state,
        task_type=task_type,
        q=q,
        page=page,
        limit=limit,
    )
    return paginated_response(
        [row.model_dump(mode="json") for row in rows], total, page, limit
    )


@router.get(
    "/{task_id}",
    summary="Get a task",
    description="Returns one task with checkpoint, result URI and queue position.",
)
async def get_task(
    task_id: str,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
    service: Annotated[TaskService, Depends(get_task_service)],
):
    row = await service.get_task(
        principal=principal, tenant_id=tenant_id, task_id=task_id
    )
    return row.model_dump(mode="json")


@router.get(
    "/{task_id}/events",
    summary="List a task's state-transition timeline",
    description=(
        "Composes the immutable task timestamps with the hash-chained audit "
        "trail. Owned by the same visibility rules as the task detail route."
    ),
)
async def task_events(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
):
    events = await _inspection(request).events(
        principal=principal, tenant_id=tenant_id, task_id=task_id
    )
    return [event.model_dump(mode="json") for event in events]


@router.get(
    "/{task_id}/logs",
    summary="Read a task's log tail",
    description="Returns recent log lines, a truncation flag and a cursor.",
)
async def task_logs(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
    tail: Annotated[int, Query(ge=1, le=10_000)] = 5000,
):
    return await _inspection(request).logs(
        principal=principal, tenant_id=tenant_id, task_id=task_id, tail=tail
    )


@router.get(
    "/{task_id}/logs/download",
    summary="Download a task's logs as plain text",
    response_class=PlainTextResponse,
)
async def download_task_logs(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
):
    content = await _inspection(request).log_text(
        principal=principal, tenant_id=tenant_id, task_id=task_id
    )
    return PlainTextResponse(
        content,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/{task_id}/artifacts",
    summary="List a task's artifacts",
    description="Returns the manifest, artifact rows and the result URI.",
)
async def task_artifacts(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
):
    return await _inspection(request).artifacts(
        principal=principal, tenant_id=tenant_id, task_id=task_id
    )


@router.get(
    "/{task_id}/artifacts/sign",
    summary="Sign an artifact download path",
    description="Returns a short-lived download URL for one artifact row.",
)
async def sign_task_artifact(
    task_id: str,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_user)],
    tenant_id: Annotated[str | None, Depends(resolve_read_tenant)],
    path: Annotated[str, Query(min_length=1, max_length=1024)],
):
    return await _inspection(request).sign(
        principal=principal,
        tenant_id=tenant_id,
        task_id=task_id,
        path=path,
    )


@router.post(
    "/{task_id}/cancel",
    summary="Cancel a task",
    description=(
        "Cancels any non-terminal task and publishes `task.cancel_requested` "
        "so the scheduler/runner tear down the Kubernetes Job."
    ),
)
async def cancel_task(
    task_id: str,
    request: Request,
    principal: Annotated[
        Principal, Depends(require_roles("employee", "tenant-admin", "platform-admin"))
    ],
    service: Annotated[TaskService, Depends(get_task_service)],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
    payload: CancelRequest | None = None,
):
    reason = payload.reason if payload else ""
    result = await service.cancel(
        principal=principal,
        tenant_id=tenant_id,
        task_id=task_id,
        reason=reason,
        request_id=request.state.request_id,
    )
    return json_response(
        ok(
            {
                "task_id": result.task.id,
                "state": result.task.state.value,
                "already_cancelled": result.already_cancelled,
                "cancelled_at": result.task.finished_at,
            }
        )
    )