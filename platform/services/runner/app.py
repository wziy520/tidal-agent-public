"""Runner FastAPI application: health, metrics and internal APIs."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST

from services.runner import metrics
from services.runner.auth import (
    TokenValidator,
    is_service_claims,
    require_service_claims,
)
from services.runner.drain import DrainController
from services.runner.heartbeat import HeartbeatService
from services.runner.jobs import JobControlService
from services.runner.models import (
    DrainRequestIn,
    HeartbeatIn,
    HeartbeatOut,
    JobActionOut,
    JobLaunchIn,
    PresignRequest,
    PresignResponse,
)
from services.runner.presign import PresignService
from tidal.errors import (
    AuthError,
    ForbiddenError,
    NotFound,
    TidalError,
    UpstreamError,
    ValidationError,
)
from tidal.models import AuditEntry
from tidal.task_approval import TaskApproval

MAX_AUDIT_PAYLOAD_BYTES = 16 * 1024
MAX_AUDIT_EVENTS = 100


class TaskRepoLike(Protocol):
    async def get(self, task_id: str): ...


PRODUCTION_REQUIRED = (
    "heartbeat",
    "token_validator",
    "drain",
    "presign",
    "job_control",
    "task_repo",
    "ready_check",
    "namespace_pool",
    "policy_client",
)


@dataclass(frozen=True)
class RunnerServices:
    heartbeat: HeartbeatService | None = None
    token_validator: TokenValidator | None = None
    drain: DrainController | None = None
    presign: PresignService | None = None
    job_control: JobControlService | None = None
    task_repo: TaskRepoLike | None = None
    ready_check: Callable[[], bool] | None = None
    # Additive (spec 10 section 5.2.3): production assembly metadata.
    namespace_pool: Any | None = None
    policy_client: Any | None = None
    workflow_runner: Any | None = None
    workflow_catalog: Any | None = None
    workflow_engine: Any | None = None
    # Approval gates relayed from the sandbox (P0-6): the runner validates the
    # task token and persists/reads the shared record.
    approvals: Any | None = None
    approval_resolver: Any | None = None
    #: Hash-chained audit repository for sandbox step/command evidence.
    audit: Any | None = None
    production: bool = False
    ready_dependencies: Mapping[str, bool] | None = None

    def missing_production_dependencies(self) -> tuple[str, ...]:
        return tuple(
            name for name in PRODUCTION_REQUIRED if getattr(self, name) is None
        )


def validate_production_services(services: RunnerServices) -> None:
    """Fail closed when a production runner is assembled with gaps."""

    if not services.production:
        return
    missing = services.missing_production_dependencies()
    if missing:
        raise UpstreamError(
            "runner_dependency_missing:" + ",".join(sorted(missing))
        )


def _envelope(code: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": message},
        "meta": None,
    }


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("missing bearer token")
    return token.strip()


def _require(value: Any, name: str) -> Any:
    if value is None:
        raise UpstreamError(f"runner_{name}_unavailable")
    return value


def _audit_ts(raw: Any) -> datetime:
    """Parse a sandbox timestamp; fall back to the runner clock."""

    if isinstance(raw, str) and raw.strip():
        try:
            value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _audit_events(body: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = body.get("events", body)
    if isinstance(raw, Mapping):
        return [raw]
    if not isinstance(raw, list) or not raw:
        raise ValidationError("audit body must be an event object or non-empty list")
    if len(raw) > MAX_AUDIT_EVENTS:
        raise ValidationError(f"at most {MAX_AUDIT_EVENTS} audit events per request")
    if not all(isinstance(item, Mapping) for item in raw):
        raise ValidationError("each audit event must be an object")
    return raw


def _action_envelope(action: Any) -> dict[str, Any]:
    return {
        "success": True,
        "data": JobActionOut(
            job_name=action.job_name, already_gone=action.already_gone
        ).model_dump(),
        # Mirrored at the top level for callers that do not unwrap the envelope.
        "job_name": action.job_name,
        "already_gone": action.already_gone,
        "error": None,
        "meta": None,
    }


def create_app(services: RunnerServices) -> FastAPI:
    validate_production_services(services)
    app = FastAPI(title="tidal-runner", version="0.1.0")

    @app.exception_handler(TidalError)
    async def _tidal_error(_request: Request, exc: TidalError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content=_envelope(exc.code, exc.message)
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400, content=_envelope("validation_error", str(exc))
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> Response:
        dependencies = dict(services.ready_dependencies or {})
        metrics.set_ready_dependencies(dependencies)
        if services.ready_check is not None:
            ready = bool(services.ready_check())
        else:
            ready = all(dependencies.values()) if dependencies else True
        body: dict[str, Any] = {
            "status": "ok" if ready else "not_ready",
        }
        if dependencies:
            body["dependencies"] = dependencies
        return JSONResponse(body, status_code=200 if ready else 503)

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return Response(
            content=metrics.render_metrics(), media_type=CONTENT_TYPE_LATEST
        )

    @app.post("/internal/v1/heartbeat", response_model=HeartbeatOut)
    async def heartbeat(request: Request, body: HeartbeatIn) -> HeartbeatOut:
        validator = _require(services.token_validator, "auth")
        claims = validator.validate(_bearer_token(request), task_id=body.task_id)
        service = _require(services.heartbeat, "heartbeat")
        return await service.record(body, tenant_id=claims.tenant)

    @app.get("/internal/v1/tasks/{task_id}/approvals/{approval_id}")
    async def get_task_approval(
        task_id: str, approval_id: str, request: Request
    ) -> dict[str, Any]:
            """Sandbox → control plane: read the shared gate record."""

            validator = _require(services.token_validator, "auth")
            claims = validator.validate(_bearer_token(request), task_id=task_id)
            store = _require(services.approvals, "approvals")
            record = await store.get(approval_id)
            if record is None or record.task_id != task_id:
                raise NotFound("approval not found")
            if record.tenant_id != claims.tenant:
                raise ForbiddenError("task token does not match tenant")
            return {
                "success": True,
                "data": record.model_dump(mode="json"),
                "error": None,
                "meta": None,
            }

    @app.put("/internal/v1/tasks/{task_id}/approvals/{approval_id}")
    async def upsert_task_approval(
            task_id: str, approval_id: str, request: Request, body: dict[str, Any]
        ) -> dict[str, Any]:
            """Sandbox → control plane: open or refresh a gate.

            Role declarations (``role:security-officer``) are resolved to active
            organisation members here, and signatures already collected on the
            same action/args hash survive a re-dispatched attempt.
            """

            validator = _require(services.token_validator, "auth")
            claims = validator.validate(_bearer_token(request), task_id=task_id)
            store = _require(services.approvals, "approvals")
            payload = dict(body)
            payload["approval_id"] = approval_id
            payload["task_id"] = task_id
            try:
                record = TaskApproval.model_validate(payload)
            except Exception as exc:  # noqa: BLE001 - pydantic boundary
                raise ValidationError(f"invalid approval record: {exc}") from exc
            if record.tenant_id != claims.tenant:
                raise ForbiddenError("task token does not match tenant")
            if any(str(uid).startswith("role:") for uid in record.approvers):
                resolver = services.approval_resolver
                if resolver is None:
                    raise UpstreamError("runner_approval_resolver_unavailable")
                resolved = await resolver(
                    list(record.approvers),
                    record.owner_uid,
                    record.required,
                )
                record = record.model_copy(update={"approvers": tuple(resolved)})
            existing = await store.get(approval_id)
            if (
                existing is not None
                and existing.task_id == task_id
                and existing.args_hash == record.args_hash
            ):
                approved = tuple(
                    uid for uid in existing.approved_by if uid in record.approvers
                )
                state = "pending"
                if len(approved) >= record.required:
                    state = "approved"
                elif existing.state == "rejected":
                    state = "rejected"
                record = record.model_copy(
                    update={"approved_by": approved, "state": state}
                )
            record = await store.upsert(record)
            return {
                "success": True,
                "data": record.model_dump(mode="json"),
                "error": None,
                "meta": None,
            }

    @app.post("/internal/v1/tasks/{task_id}/audit", status_code=202)
    async def append_task_audit(
        task_id: str, request: Request, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Sandbox → control plane: append step/command audit evidence.

        The task token binds the write to the task and its tenant.  Payloads
        are bounded so a compromised sandbox cannot flood the hash-chain.
        """

        validator = _require(services.token_validator, "auth")
        claims = validator.validate(_bearer_token(request), task_id=task_id)
        sink = _require(services.audit, "audit")
        # Validate the whole batch before writing so a malformed event cannot
        # leave half of a batch in the hash chain.
        entries: list[AuditEntry] = []
        for event in _audit_events(body):
            action = str(event.get("action") or "").strip()
            if not action or len(action) > 200:
                raise ValidationError("audit action is required (max 200 chars)")
            payload = event.get("payload") or {}
            if not isinstance(payload, Mapping):
                raise ValidationError("audit payload must be an object")
            payload_dict = dict(payload)
            encoded = json.dumps(payload_dict, default=str).encode("utf-8")
            if len(encoded) > MAX_AUDIT_PAYLOAD_BYTES:
                raise ValidationError("audit payload is too large")
            entries.append(
                AuditEntry(
                    entry_id=uuid.uuid4().hex,
                    tenant_id=claims.tenant,
                    actor=f"task:{task_id}",
                    action=action,
                    target=str(event.get("target") or task_id)[:200],
                    payload=payload_dict,
                    ts=_audit_ts(event.get("ts")),
                )
            )
        for entry in entries:
            await sink.append(entry)
        return {
            "success": True,
            "data": {"task_id": task_id, "written": len(entries)},
            "error": None,
            "meta": None,
        }

    @app.post("/internal/v1/tasks/{task_id}/drain")
    async def drain_endpoint(
        task_id: str, request: Request, body: DrainRequestIn
    ) -> dict[str, Any]:
        validator = _require(services.token_validator, "auth")
        # Bind the token to the task *and* the tenant recorded on the Job so a
        # token for task A can never drain task B (IDOR) or cross tenants.
        claims = validator.validate(_bearer_token(request), task_id=task_id)
        repo = _require(services.task_repo, "task_repo")
        controller = _require(services.drain, "drain")
        task = await repo.get(task_id)
        if task is None:
            raise NotFound(f"task not found: {task_id}")
        if claims.tenant != task.tenant_id:
            raise ForbiddenError("task token does not match tenant")
        if services.job_control is not None:
            job_tenant = await services.job_control.tenant_for_task(task_id)
            if job_tenant is not None and job_tenant != claims.tenant:
                raise ForbiddenError("task token does not match job tenant")
        result = await controller.request_drain(task, body.reason, body.deadline_s)
        return {
            "success": True,
            "data": {
                "drained": result is not None,
                "job_name": result.job_name if result else None,
            },
            "error": None,
            "meta": None,
        }

    @app.post("/internal/v1/jobs", status_code=201)
    async def launch_job(
        request: Request, body: JobLaunchIn
    ) -> dict[str, Any]:
        """Get-or-create a Job for an admitted task (scheduler -> runner)."""

        validator = _require(services.token_validator, "auth")
        claims = validator.validate(_bearer_token(request))
        require_service_claims(claims)
        control = _require(services.job_control, "job_control")
        job_name = await control.launch(body.task, body.tenant)
        return {
            "success": True,
            "data": {"job_name": job_name},
            "job_name": job_name,
            "error": None,
            "meta": None,
        }

    @app.post("/internal/v1/jobs/{job_name}/cancel")
    async def cancel_job(job_name: str, request: Request) -> dict[str, Any]:
        validator = _require(services.token_validator, "auth")
        control = _require(services.job_control, "job_control")
        claims = validator.validate(_bearer_token(request))
        binding = await control.binding(job_name)
        if binding is not None and not is_service_claims(claims):
            task_id, tenant_id = binding
            if claims.sub != task_id or claims.tenant != tenant_id:
                raise ForbiddenError("job token does not match task binding")
        action = await control.cancel(job_name)
        return _action_envelope(action)

    @app.post("/internal/v1/jobs/{job_name}/drain")
    async def drain_job(job_name: str, request: Request) -> dict[str, Any]:
        validator = _require(services.token_validator, "auth")
        control = _require(services.job_control, "job_control")
        claims = validator.validate(_bearer_token(request))
        binding = await control.binding(job_name)
        if binding is not None and not is_service_claims(claims):
            task_id, tenant_id = binding
            if claims.sub != task_id or claims.tenant != tenant_id:
                raise ForbiddenError("job token does not match task binding")
        action = await control.drain(job_name)
        return _action_envelope(action)

    @app.post("/internal/v1/artifacts/presign", response_model=PresignResponse)
    async def presign_endpoint(
        request: Request, body: PresignRequest
    ) -> PresignResponse:
        validator = _require(services.token_validator, "auth")
        validator.validate(
            _bearer_token(request), task_id=body.task_id, tenant_id=body.tenant_id
        )
        service = _require(services.presign, "presign")
        return await service.presign(body)

    return app
