"""Task submission: workflow/template contract, quotas, idempotency, persistence.

A submission takes one of two contract paths:

* **Workflow** (``workflow_id`` present): the ``WorkflowDef.params_schema`` is
  the single source of truth.  The raw params are validated here, merged with
  the definition's distribution targets, and the workflow clearance is written
  onto the task as a floor (it can never be lowered).
* **Legacy template/type**: the five typed schemas stay backward compatible;
  their params are adapted to the runtime handler models before persistence so
  the platform shape and the sandbox shape no longer diverge.

Batch/matrix submissions expand into one task per variant, sharing a
``batch_id``; validation is all-or-nothing.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.handler_contract import adapt_task_params
from services.apiserver.metrics import ApiMetrics
from services.apiserver.repository.protocols import (
    IdempotencyRecord,
    OutboxEvent,
    RepoBundle,
)
from services.apiserver.schemas.tasks import (
    TaskSubmitRequest,
    validate_task_schedule,
)
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.canonical import sha256_hex
from services.apiserver.services.governance import (
    TaskGovernance,
    resolve_data_level,
    resolve_task_governance,
)
from services.apiserver.services.quota_service import QuotaService, SoftQuotaState
from services.apiserver.services.task_queries import fetch_all_tasks
from services.apiserver.services.template_service import TemplateService
from services.apiserver.settings import APISettings
from services.apiserver.template_support import (
    WorkflowCatalog,
    get_workflow_catalog,
)
from services.policy.quota_gate import request_for_submission
from tidal.clearance import (
    clearance_rank,
    enforce_clearance_floor,
    resolve_clearance,
    resolve_reviewer,
    select_org_reviewer,
)
from tidal.errors import Conflict, ForbiddenError, NotFound, ValidationError
from tidal.models import QueueEntry, Task, TaskType
from tidal.statemachine import TaskState

IDEMPOTENCY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubmitResult:
    task: Task
    replayed: bool
    quota_state: str | None
    queue_position: int
    tasks: tuple[Task, ...] = ()
    batch_id: str | None = None


@dataclass(frozen=True)
class _PreparedTask:
    task_type: TaskType
    title: str
    params: dict[str, Any]
    priority: int
    deadline: datetime | None
    deadline_kind: str
    est_cpu: float
    est_mem_gb: float
    est_duration_s: int
    clearance: str
    reviewer_uid: str | None = None
    batch_id: str | None = None
    batch_index: int = 0
    batch_size: int = 1
    parent_task_id: str | None = None


@dataclass(frozen=True)
class _SubmitContext:
    principal: Principal
    create: _PreparedTask
    tenant_id: str
    priority: int
    soft: SoftQuotaState
    fingerprint: str
    idempotency_key: str | None
    template_id: str | None
    template_version: int | None
    governance: TaskGovernance
    org_unit_id: str | None
    now: datetime
    request_id: str


class TaskSubmitter:
    def __init__(
        self,
        repos: RepoBundle,
        settings: APISettings,
        audit: AuditService,
        quota: QuotaService,
        templates: TemplateService,
        metrics: ApiMetrics | None = None,
        distribution_guard: Any | None = None,
        mcp_guard: Any | None = None,
        org_quota: Any | None = None,
        policy_data: Any | None = None,
        workflow_catalog: WorkflowCatalog | None = None,
        org_directory: Any | None = None,
    ) -> None:
        self._repos = repos
        self._settings = settings
        self._audit = audit
        self._quota = quota
        self._templates = templates
        self._metrics = metrics
        self._distribution_guard = distribution_guard
        self._mcp_guard = mcp_guard
        self._org_quota = org_quota
        self._policy_data = policy_data
        self._workflow_catalog = workflow_catalog
        self._org_directory = org_directory
        self._enqueue_seq = 0

    @property
    def workflow_catalog(self) -> WorkflowCatalog:
        if self._workflow_catalog is None:
            self._workflow_catalog = get_workflow_catalog()
        return self._workflow_catalog

    async def _directory_reviewer(
        self, *, owner_uid: str, now: Any
    ) -> str | None:
        """Resolve an independent reviewer from the owner's org unit.

        P0-7 closed the "owner-only" gap, but the submitter still had to type
        a reviewer uid by hand.  Production wiring injects the org directory;
        the same-unit membership list is the authority for who may review.
        A missing directory/membership is not an error: the tenant-owner
        fallback and the fail-closed ``resolve_reviewer`` contract still
        apply.
        """

        directory = self._org_directory
        if directory is None:
            return None
        by_uid = getattr(directory, "by_uid", None)
        list_by_org = getattr(directory, "list_by_org", None)
        if not callable(by_uid) or not callable(list_by_org):
            return None
        try:
            membership = await by_uid(owner_uid)
            if membership is None:
                return None
            members = await list_by_org(membership.org_unit_id)
        except Exception:  # noqa: BLE001 - directory edge must not break submit
            LOGGER.warning(
                "org_reviewer_resolution_failed",
                extra={"owner_uid": owner_uid},
                exc_info=True,
            )
            return None
        return select_org_reviewer(members, owner_uid=owner_uid, now=now)

    async def submit(
        self,
        *,
        principal: Principal,
        request: TaskSubmitRequest,
        tenant_id: str,
        idempotency_key: str | None,
        request_id: str = "",
        ip: str | None = None,
    ) -> SubmitResult:
        if idempotency_key is not None and not IDEMPOTENCY_PATTERN.fullmatch(
            idempotency_key
        ):
            raise ValidationError("Idempotency-Key has an invalid format")
        if idempotency_key is None:
            return await self._create(
                await self._prepare_many(
                    principal, request, tenant_id, None, request_id
                )
            )
        # Defect 11: replay lookup must precede quota/rate-limit enforcement so
        # an already-accepted submission is never rejected with 429.
        async with self._repos.idempotency.lock(tenant_id, idempotency_key):
            existing = await self._repos.idempotency.get(tenant_id, idempotency_key)
            if existing is not None:
                return await self._replay(
                    principal=principal,
                    record=existing,
                    request=request,
                    idempotency_key=idempotency_key,
                    request_id=request_id,
                )
            return await self._create(
                await self._prepare_many(
                    principal, request, tenant_id, idempotency_key, request_id
                )
            )

    # -- preparation -------------------------------------------------------
    async def _prepare_many(
        self,
        principal: Principal,
        request: TaskSubmitRequest,
        tenant_id: str,
        idempotency_key: str | None,
        request_id: str,
    ) -> list[_SubmitContext]:
        tenant = await self._repos.tenants.get(tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        variants = (
            request.batch.expand(request.params)
            if request.batch is not None
            else [dict(request.params)]
        )
        if not variants:
            raise ValidationError("batch must expand to at least one task")
        fingerprint = sha256_hex(request.model_dump(mode="json"))
        batch_id = uuid.uuid4().hex if request.batch is not None else None
        contexts: list[_SubmitContext] = []
        for index, variant in enumerate(variants):
            child = request.model_copy(
                update={"params": variant, "batch": None}
            )
            contexts.append(
                await self._prepare_one(
                    principal=principal,
                    request=child,
                    tenant=tenant,
                    idempotency_key=idempotency_key if index == 0 else None,
                    request_id=request_id,
                    fingerprint=fingerprint,
                    batch_id=batch_id,
                    batch_index=index,
                    batch_size=len(variants),
                )
            )
        return contexts

    async def _prepare_one(
        self,
        *,
        principal: Principal,
        request: TaskSubmitRequest,
        tenant: Any,
        idempotency_key: str | None,
        request_id: str,
        fingerprint: str,
        batch_id: str | None,
        batch_index: int,
        batch_size: int,
    ) -> _SubmitContext:
        now = self._repos.clock()
        tenant_id = tenant.id
        if request.workflow_id is not None:
            prepared, template_id, version = await self._prepare_workflow(
                principal=principal,
                request=request,
                tenant=tenant,
                batch_id=batch_id,
                batch_index=batch_index,
                batch_size=batch_size,
                now=now,
            )
        else:
            (
                prepared,
                template_id,
                version,
                governance,
            ) = await self._prepare_legacy(
                principal=principal,
                request=request,
                tenant=tenant,
                tenant_id=tenant_id,
                batch_id=batch_id,
                batch_index=batch_index,
                batch_size=batch_size,
                now=now,
            )
        validate_task_schedule(prepared, now)
        # Check both the submitted shape and the adapted runtime shape so a
        # cross-tenant URI cannot slip through the legacy adapter.
        self._validate_tenant_uris(request.params, tenant_id)
        self._validate_tenant_uris(prepared.params, tenant_id)
        params_doc = dict(prepared.params)
        if self._distribution_guard is not None:
            await self._distribution_guard.validate_submission(
                owner_uid=principal.uid,
                params=params_doc,
                now=now,
            )
        if self._mcp_guard is not None:
            await self._mcp_guard.validate_submission(
                principal=principal,
                params=params_doc,
                now=now,
                request_id=request_id,
            )
        await self._quota.check_hard(
            tenant,
            est_cpu=prepared.est_cpu,
            est_mem_gb=prepared.est_mem_gb,
            actor=principal.uid,
            request_id=request_id,
        )
        if self._org_quota is not None:
            # Hierarchical ancestor-min quota (E1-T2) on the submit path;
            # a deny raises QuotaExceeded before the task row is written.
            await self._org_quota.check_tenant(
                tenant,
                request_for_submission(
                    est_cpu=prepared.est_cpu,
                    est_duration_s=prepared.est_duration_s,
                ),
                now=now,
                actor=principal.uid,
                request_id=request_id,
            )
        soft = await self._quota.check_soft(tenant, now)
        priority = prepared.priority
        if soft.exceeded:
            priority = max(0, priority - self._settings.soft_priority_penalty)
        if request.workflow_id is not None:
            governance = resolve_task_governance(
                tenant=tenant,
                template_id=None,
                policy_data=self._policy_data,
                requested_level=prepared.clearance,
                requested_zone=request.zone,
            )
        if clearance_rank(governance.data_level.value) > clearance_rank(
            prepared.clearance
        ):
            prepared = _PreparedTask(
                **{
                    **prepared.__dict__,
                    "clearance": governance.data_level.value,
                }
            )
        prepared = _PreparedTask(
            **{**prepared.__dict__, "priority": priority}
        )
        return _SubmitContext(
            principal=principal,
            create=prepared,
            tenant_id=tenant_id,
            priority=priority,
            soft=soft,
            fingerprint=fingerprint,
            idempotency_key=idempotency_key,
            template_id=template_id,
            template_version=version,
            governance=governance,
            org_unit_id=governance.org_unit_id,
            now=now,
            request_id=request_id,
        )

    async def _prepare_workflow(
        self,
        *,
        principal: Principal,
        request: TaskSubmitRequest,
        tenant: Any,
        batch_id: str | None,
        batch_index: int,
        batch_size: int,
        now: Any,
    ) -> tuple[_PreparedTask, None, None]:
        workflow_id = str(request.workflow_id)
        catalog = self.workflow_catalog
        workflow = catalog.get(workflow_id)
        if workflow.task_type is not request.task_type:
            raise ValidationError(
                f"task_type {request.task_type.value} does not match workflow "
                f"{workflow_id} ({workflow.task_type.value})"
            )
        requested = _requested_clearance(request, request.params)
        submission = catalog.validate_submission(
            workflow_id, request.params, requested_clearance=requested
        )
        # Template/governance baseline can only raise the workflow floor.
        baseline = resolve_data_level(None, None, self._policy_data)
        if requested is not None:
            enforce_clearance_floor(requested, baseline, field="clearance")
        level = resolve_clearance(
            requested=max(
                [submission.clearance, baseline.value],
                key=clearance_rank,
            ),
            workflow=workflow,
        )
        reviewer = resolve_reviewer(
            clearance=level,
            owner_uid=principal.uid,
            tenant_owner_uid=getattr(tenant, "owner_uid", None),
            requested=request.reviewer_uid,
            org_reviewer_uid=await self._directory_reviewer(
                owner_uid=principal.uid, now=now
            ),
        )
        prepared = _PreparedTask(
            task_type=request.task_type,
            title=request.title,
            params=submission.params,
            priority=request.priority,
            deadline=request.deadline,
            deadline_kind=request.deadline_kind,
            est_cpu=request.est_cpu,
            est_mem_gb=request.est_mem_gb,
            est_duration_s=request.est_duration_s,
            clearance=level,
            reviewer_uid=reviewer,
            batch_id=batch_id,
            batch_index=batch_index,
            batch_size=batch_size,
        )
        return prepared, None, None

    async def _prepare_legacy(
        self,
        *,
        principal: Principal,
        request: TaskSubmitRequest,
        tenant: Any,
        tenant_id: str,
        batch_id: str | None,
        batch_index: int,
        batch_size: int,
        now: Any,
    ) -> tuple[_PreparedTask, str | None, int | None, TaskGovernance]:
        create, template_id, version = await self._templates.apply_for_submit(
            request, tenant_id
        )
        sensitivity = None
        if template_id is not None:
            record = await self._repos.templates.get(template_id)
            sensitivity = getattr(record, "sensitivity", None) if record else None
        requested = _requested_clearance(request, request.params)
        template_floor = resolve_clearance(template_sensitivity=sensitivity)
        if requested is not None:
            enforce_clearance_floor(requested, template_floor, field="clearance")
        policy_floor = resolve_data_level(None, template_id, self._policy_data)
        if requested is not None:
            enforce_clearance_floor(
                requested, policy_floor.value, field="clearance"
            )
        level = resolve_clearance(
            requested=max(
                [template_floor, policy_floor.value]
                + ([requested] if requested is not None else []),
                key=clearance_rank,
            ),
            template_sensitivity=sensitivity,
        )
        governance = resolve_task_governance(
            tenant=tenant,
            template_id=template_id,
            policy_data=self._policy_data,
            requested_level=level,
            requested_zone=request.zone,
        )
        level = max(level, governance.data_level.value, key=clearance_rank)
        reviewer = resolve_reviewer(
            clearance=level,
            owner_uid=principal.uid,
            tenant_owner_uid=getattr(tenant, "owner_uid", None),
            requested=request.reviewer_uid,
            org_reviewer_uid=await self._directory_reviewer(
                owner_uid=principal.uid, now=now
            ),
        )
        prepared = _PreparedTask(
            task_type=create.task_type,
            title=create.title,
            params=adapt_task_params(
                create.task_type, create.params.model_dump(mode="json")
            ),
            priority=create.priority,
            deadline=create.deadline,
            deadline_kind=create.deadline_kind,
            est_cpu=create.est_cpu,
            est_mem_gb=create.est_mem_gb,
            est_duration_s=create.est_duration_s,
            clearance=level,
            reviewer_uid=reviewer,
            batch_id=batch_id,
            batch_index=batch_index,
            batch_size=batch_size,
        )
        return prepared, template_id, version, governance

    @staticmethod
    def _validate_tenant_uris(params: dict[str, Any], tenant_id: str) -> None:
        uris: list[Any] = []
        for key in ("input_uris", "snapshot_uris"):
            uris.extend(params.get(key) or [])
        for key in ("source_uri", "eval_suite_uri"):
            if params.get(key):
                uris.append(params[key])
        prefix = f"s3://tidal-artifacts/{tenant_id}/"
        for uri in uris:
            if not isinstance(uri, str) or not uri.startswith("s3://"):
                continue
            if not uri.startswith(prefix):
                raise ValidationError(
                    f"artifact uri must be under the tenant prefix {prefix!r}"
                )

    # -- persistence -------------------------------------------------------
    async def _create(self, contexts: list[_SubmitContext]) -> SubmitResult:
        if not contexts:
            raise ValidationError("submission must create at least one task")
        tasks: list[Task] = []
        events: list[Any] = []
        entries: list[QueueEntry] = []
        for context in contexts:
            task, event = _build_task(context, self._settings.max_attempts)
            tasks.append(task)
            events.append(event)
            entries.append(_build_entry(task, self._next_seq()))
        async with self._repos.transaction():
            for task, entry, context in zip(tasks, entries, contexts, strict=True):
                await self._save(task, entry, context)
                await self._audit_success(task, context)
            for event in events:
                await self._repos.events.publish(event)
            for task, context in zip(tasks, contexts, strict=True):
                await self._enqueue_outbox(task, context)
        if self._metrics is not None:
            self._metrics.submits.labels(result="created").inc(len(tasks))
        first = tasks[0]
        position = await self._repos.queue.position(first.id)
        return SubmitResult(
            task=first,
            replayed=False,
            quota_state=contexts[0].soft.header_value,
            queue_position=position,
            tasks=tuple(tasks),
            batch_id=first.batch_id,
        )

    async def _save(
        self, task: Task, entry: QueueEntry, context: _SubmitContext
    ) -> None:
        await self._repos.tasks.save(task)
        await self._repos.queue.enqueue(entry)
        if context.idempotency_key is not None:
            await self._repos.idempotency.put(
                IdempotencyRecord(
                    tenant_id=context.tenant_id,
                    key=context.idempotency_key,
                    fingerprint=context.fingerprint,
                    task_id=task.id,
                    created_at=context.now,
                )
            )

    async def _audit_success(self, task: Task, context: _SubmitContext) -> None:
        await self._audit.append(
            tenant_id=context.tenant_id,
            actor=context.principal.uid,
            action="task.submitted",
            resource_type="task",
            resource_id=task.id,
            payload={
                "task_id": task.id,
                "task_type": task.task_type.value,
                "template_id": context.template_id,
                "template_version": context.template_version,
                "workflow_id": task.params.get("workflow_id"),
                "clearance": task.clearance,
                "data_level": task.data_level.value,
                "reviewer_uid": task.reviewer_uid,
                "batch_id": task.batch_id,
                "batch_index": task.batch_index,
                "batch_size": task.batch_size,
                "priority": task.priority,
            },
            request_id=context.request_id,
        )
        if context.soft.exceeded:
            await self._audit_soft(task, context)

    async def _audit_soft(self, task: Task, context: _SubmitContext) -> None:
        await self._audit.append(
            tenant_id=context.tenant_id,
            actor=context.principal.uid,
            action="quota.soft_exceeded",
            resource_type="quota",
            resource_id=task.id,
            payload={
                "metric": context.soft.metric,
                "quota": context.soft.quota,
                "used": context.soft.used,
                "task_id": task.id,
            },
            request_id=context.request_id,
        )

    async def _enqueue_outbox(self, task: Task, context: _SubmitContext) -> None:
        await self._repos.outbox.append(
            OutboxEvent(
                topic="task.submitted",
                tenant_id=context.tenant_id,
                payload={
                    "task_id": task.id,
                    "tenant_id": context.tenant_id,
                    "state": task.state.value,
                    "batch_id": task.batch_id,
                    "workflow_id": task.params.get("workflow_id"),
                    "request_id": context.request_id,
                    "occurred_at": context.now.isoformat(),
                },
                created_at=context.now,
                request_id=context.request_id,
            )
        )

    async def _replay(
        self,
        *,
        principal: Principal,
        record: IdempotencyRecord,
        request: TaskSubmitRequest,
        idempotency_key: str,
        request_id: str,
    ) -> SubmitResult:
        key = str(idempotency_key)
        task = await self._repos.tasks.get(record.task_id)
        if task is None:
            raise Conflict("idempotency record references a missing task")
        # Defect 11: the key is client-chosen; only its owner may replay.
        if task.owner_uid != principal.uid:
            await self._audit.append(
                tenant_id=record.tenant_id,
                actor=principal.uid,
                action="task.idempotency_forbidden",
                resource_type="task",
                resource_id=task.id,
                payload={"task_id": task.id, "key_hash": sha256_hex(key)},
                request_id=request_id,
            )
            raise ForbiddenError(
                "Idempotency-Key belongs to another user",
                code="IDEMPOTENCY_FORBIDDEN",
            )
        fingerprint = sha256_hex(request.model_dump(mode="json"))
        if record.fingerprint != fingerprint:
            await self._audit.append(
                tenant_id=record.tenant_id,
                actor=principal.uid,
                action="task.idempotency_conflict",
                resource_type="task",
                resource_id=record.task_id,
                payload={"key_hash": sha256_hex(key), "request_id": request_id},
                request_id=request_id,
            )
            raise Conflict(
                "the same Idempotency-Key was used with a different request body",
                code="IDEMPOTENCY_CONFLICT",
                details=[{"task_id": record.task_id}],
            )
        await self._audit.append(
            tenant_id=record.tenant_id,
            actor=principal.uid,
            action="task.submit_replayed",
            resource_type="task",
            resource_id=task.id,
            payload={"task_id": task.id, "idempotency_key_hash": sha256_hex(key)},
            request_id=request_id,
        )
        if self._metrics is not None:
            self._metrics.submits.labels(result="replayed").inc()
        tasks = (task,)
        if task.batch_id:
            all_tasks = await fetch_all_tasks(self._repos, record.tenant_id)
            tasks = tuple(
                sorted(
                    (item for item in all_tasks if item.batch_id == task.batch_id),
                    key=lambda item: item.batch_index,
                )
            )
        position = await self._repos.queue.position(task.id)
        return SubmitResult(
            task=task,
            replayed=True,
            quota_state=None,
            queue_position=position,
            tasks=tasks,
            batch_id=task.batch_id,
        )

    def _next_seq(self) -> int:
        self._enqueue_seq += 1
        return self._enqueue_seq


def _requested_clearance(
    request: TaskSubmitRequest, params: dict[str, Any]
) -> str | None:
    """Highest explicit classification across envelope and routing params."""

    values = [
        value
        for value in (
            request.clearance,
            request.data_level,
            params.get("clearance"),
            params.get("data_level"),
        )
        if value is not None
    ]
    if not values:
        return None
    return max(
        (str(getattr(value, "value", value)).upper() for value in values),
        key=clearance_rank,
    )


def _build_task(context: _SubmitContext, max_attempts: int) -> tuple[Task, Any]:
    create = context.create
    task = Task(
        id=uuid.uuid4().hex,
        tenant_id=context.tenant_id,
        owner_uid=context.principal.uid,
        task_type=create.task_type,
        title=create.title,
        params=dict(create.params),
        priority=context.priority,
        deadline=create.deadline,
        idempotency_key=context.idempotency_key,
        max_attempts=max_attempts,
        est_cpu=create.est_cpu,
        est_mem_gb=create.est_mem_gb,
        est_duration_s=create.est_duration_s,
        org_unit_id=context.governance.org_unit_id,
        project_id=context.governance.project_id,
        data_level=context.governance.data_level,
        zone=context.governance.zone,
        clearance=create.clearance,
        reviewer_uid=create.reviewer_uid,
        batch_id=create.batch_id,
        batch_index=create.batch_index,
        batch_size=create.batch_size,
        parent_task_id=create.parent_task_id,
        created_at=context.now,
        updated_at=context.now,
    )
    return task.transition(
        TaskState.QUEUED,
        context.now,
        reason="submitted",
        actor=context.principal.uid,
    )


def _build_entry(task: Task, enqueue_seq: int) -> QueueEntry:
    return QueueEntry(
        task_id=task.id,
        tenant_id=task.tenant_id,
        priority=task.priority,
        deadline=task.deadline,
        enqueue_seq=enqueue_seq,
        queued_at=task.created_at,
        est_cpu=task.est_cpu,
        est_mem_gb=task.est_mem_gb,
    )