"""Task templates: declarative validation, versioning, defaults and seeds."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.tasks import TaskCreateAdapter
from services.apiserver.schemas.templates import (
    TemplateCreate,
    TemplateRead,
    TemplateRecord,
)
from services.apiserver.seed_templates import SEED_TEMPLATES
from services.apiserver.services.audit_service import AuditService
from services.apiserver.template_support import (
    _apply_template_floor,
    _check_identity,
    _record_from_payload,
    _record_from_seed,
    _to_read,
    _validate_params_schema,
    _validate_with_schema,
    deep_merge,
)
from tidal.errors import Conflict, ForbiddenError, NotFound, ValidationError
from tidal.models import TaskType

_PLATFORM_SCOPE = "platform"


class TemplateService:
    def __init__(self, repos: RepoBundle, audit: AuditService) -> None:
        self._repos = repos
        self._audit = audit
        self._seed_lock = asyncio.Lock()
        self._seeded = False

    # -- submission-time merge ------------------------------------------------
    #: Fields that belong to the workflow/submission envelope, not to a legacy
    #: typed params model.  They are removed before the discriminated union
    #: validates the merged template payload.
    _SUBMIT_ONLY_FIELDS = frozenset(
        {
            "workflow_id",
            "data_level",
            "clearance",
            "zone",
            "reviewer_uid",
            "batch",
        }
    )

    #: Delivery/context envelope keys that ride beside business params in every
    #: task type.  Seed template schemas declare ``additionalProperties:false``
    #: for their business fields only, so validating these keys against the
    #: template schema rejected the wizard's "template + delivery target" flow
    #: with HTTP 400.  They are split out, validated by the typed params model
    #: (DistributionTarget), and merged back afterwards.
    _ENVELOPE_PARAM_FIELDS = frozenset(
        {"distribution", "context_refs", "mcp_tools", "adoption_distribution"}
    )

    async def apply_for_submit(
        self, request: Any, tenant_id: str
    ) -> tuple[Any, str | None, int | None]:
        raw = request.model_dump(
            exclude_unset=True, exclude=self._SUBMIT_ONLY_FIELDS
        )
        if request.template_id is None:
            return TaskCreateAdapter.validate_python(raw), None, None
        record = await self._repos.templates.get(request.template_id)
        if record is None or not record.is_active:
            raise NotFound("template not found")
        if record.scope != _PLATFORM_SCOPE and record.tenant_id != tenant_id:
            raise NotFound("template not found")
        if record.task_type != request.task_type:
            raise ValidationError("task_type does not match the template")
        if (
            request.template_version is not None
            and request.template_version != record.version
        ):
            raise ValidationError("template version is not the active version")
        merged_params = deep_merge(record.defaults, request.params)
        business_params = {
            key: value
            for key, value in merged_params.items()
            if key not in self._ENVELOPE_PARAM_FIELDS
        }
        envelope = {
            key: value
            for key, value in merged_params.items()
            if key in self._ENVELOPE_PARAM_FIELDS
        }
        # Template schemas describe business fields only; the envelope is
        # validated by the discriminated params union below.
        _validate_with_schema(record.params_schema, business_params)
        raw["params"] = {**business_params, **envelope}
        create = TaskCreateAdapter.validate_python(raw)
        create = _apply_template_floor(create, record)
        return create, record.id, record.version

    # -- read paths -----------------------------------------------------------
    async def ensure_seeded(self) -> None:
        if self._seeded:
            return
        async with self._seed_lock:
            if self._seeded:
                return
            existing = await self._repos.templates.list_all()
            names = {(record.scope, record.tenant_id, record.name) for record in existing}
            for spec in SEED_TEMPLATES:
                slot = (spec["scope"], spec.get("tenant_id"), spec["name"])
                if slot in names:
                    continue
                record = _record_from_seed(spec, self._repos.clock())
                await self._repos.templates.save(record)
                names.add(slot)
            self._seeded = True

    async def list_templates(
        self,
        principal: Principal,
        *,
        task_type: TaskType | None,
        scope: str | None,
        page: int,
        limit: int,
    ) -> tuple[list[TemplateRead], int]:
        await self.ensure_seeded()
        records = await self._repos.templates.list_all()
        visible = [
            record
            for record in records
            if record.is_active and self._visible(principal, record)
        ]
        if task_type is not None:
            visible = [record for record in visible if record.task_type == task_type]
        if scope is not None:
            visible = [record for record in visible if record.scope == scope]
        visible.sort(key=lambda record: (record.name, -record.version))
        total = len(visible)
        start = (page - 1) * limit
        return [_to_read(item) for item in visible[start : start + limit]], total

    async def get_template(self, principal: Principal, template_id: str) -> TemplateRead:
        await self.ensure_seeded()
        record = await self._repos.templates.get(template_id)
        if record is None or not self._visible(principal, record):
            raise NotFound("template not found")
        return _to_read(record)

    # -- write paths ----------------------------------------------------------
    async def create_template(
        self,
        principal: Principal,
        payload: TemplateCreate,
        *,
        tenant_id: str | None,
        request_id: str = "",
    ) -> TemplateRead:
        _validate_params_schema(payload.params_schema)
        target_tenant = self._target_tenant(principal, payload.scope, tenant_id)
        await self.ensure_seeded()
        await self._ensure_name_free(payload, target_tenant)
        record = _record_from_payload(
            principal.uid, payload, target_tenant, self._repos.clock()
        )
        async with self._repos.transaction():
            await self._repos.templates.save(record)
            await self._audit_created(record, request_id)
        return _to_read(record)

    async def _ensure_name_free(
        self, payload: TemplateCreate, target_tenant: str | None
    ) -> None:
        for record in await self._repos.templates.list_all():
            if (
                record.scope == payload.scope
                and record.tenant_id == target_tenant
                and record.name == payload.name
                and record.is_active
            ):
                raise Conflict("template name is already active in this scope")

    async def _audit_created(self, record: TemplateRecord, request_id: str) -> None:
        await self._audit.append(
            tenant_id=record.tenant_id,
            actor=record.created_by,
            action="template.created",
            resource_type="template",
            resource_id=record.id,
            payload={
                "template_id": record.id,
                "name": record.name,
                "task_type": record.task_type.value,
            },
            request_id=request_id,
        )

    async def publish_version(
        self,
        principal: Principal,
        template_id: str,
        payload: TemplateCreate,
        *,
        request_id: str = "",
    ) -> TemplateRead:
        _validate_params_schema(payload.params_schema)
        current = await self._repos.templates.get(template_id)
        if current is None or not current.is_active:
            raise NotFound("template not found")
        self._require_publish_rights(principal, current)
        _check_identity(current, payload)
        now = self._repos.clock()
        record = current.model_copy(
            update={
                "id": uuid.uuid4().hex,
                "display_name": payload.display_name,
                "params_schema": payload.params_schema,
                "defaults": payload.defaults,
                "artifact_schema": payload.artifact_schema,
                "checkpoint_unit": payload.checkpoint_unit,
                "est_cpu": payload.est_cpu,
                "est_mem_gb": payload.est_mem_gb,
                "est_duration_s": payload.est_duration_s,
                "trust_level": payload.trust_level,
                "description": payload.description,
                "roles": list(payload.roles),
                "zero_code": payload.zero_code,
                "example_params": dict(payload.example_params),
                "artifacts": list(payload.artifacts),
                "sensitivity": payload.sensitivity,
                "version": current.version + 1,
                "is_active": True,
                "created_by": principal.uid,
                "created_at": now,
            }
        )
        async with self._repos.transaction():
            await self._repos.templates.save(current.model_copy(update={"is_active": False}))
            await self._repos.templates.save(record)
            await self._audit.append(
                tenant_id=record.tenant_id,
                actor=principal.uid,
                action="template.version_published",
                resource_type="template",
                resource_id=record.id,
                payload={
                    "template_id": record.id,
                    "name": record.name,
                    "version": record.version,
                },
                request_id=request_id,
            )
        return _to_read(record)

    # -- permissions ----------------------------------------------------------
    @staticmethod
    def _visible(principal: Principal, record: TemplateRecord) -> bool:
        if principal.role in {"platform-admin", "auditor"}:
            return True
        if record.scope == _PLATFORM_SCOPE:
            return True
        return record.tenant_id == principal.tenant_id

    @staticmethod
    def _target_tenant(
        principal: Principal, scope: str, tenant_id: str | None
    ) -> str | None:
        if scope == _PLATFORM_SCOPE:
            if principal.role != "platform-admin":
                raise ForbiddenError("only platform-admin may create platform templates")
            return None
        if principal.role == "employee":
            raise ForbiddenError("employees cannot create templates")
        if principal.role == "auditor":
            raise ForbiddenError("auditors cannot create templates")
        if principal.role == "platform-admin":
            return tenant_id or principal.tenant_id
        return principal.tenant_id

    @staticmethod
    def _require_publish_rights(principal: Principal, record: TemplateRecord) -> None:
        if record.scope == _PLATFORM_SCOPE:
            if principal.role != "platform-admin":
                raise ForbiddenError("only platform-admin may publish platform templates")
            return
        if principal.role == "platform-admin":
            return
        if principal.role != "tenant-admin" or record.tenant_id != principal.tenant_id:
            raise ForbiddenError("not allowed to publish this template")
