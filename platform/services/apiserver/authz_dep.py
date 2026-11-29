"""RBAC x ABAC plumbing for the API server (E1 PEP-1).

RBAC (JWT role) remains the coarse gate; this module resolves organisation
attributes, builds the PEP-1 decision request and records denials.  The
policy client may be absent (policy fully disabled), in which case callers
behave as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import Request

from services.apiserver.auth.jwt import Principal
from services.apiserver.schemas.tasks import TaskSubmitRequest
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.governance import resolve_data_level
from services.policy.bundle import PolicyData
from services.policy.client import PolicyClient
from tidal.authz import (
    ActionAttributes,
    ContextAttributes,
    Decision,
    DecisionRequest,
    Operations,
    ResourceAttributes,
)
from tidal.models import Tenant
from tidal.org import DataLevel, PrincipalAttributes
from tidal.principal import build_principal

_ADMIN_ROLES = frozenset({"tenant-admin", "platform-admin", "auditor"})


def get_policy_client(request: Request) -> PolicyClient | None:
    return getattr(request.app.state, "policy_client", None)


def get_org_directory(request: Request):
    return getattr(request.app.state, "org_directory", None)


async def resolve_subject(
    principal: Principal,
    *,
    directory,
    now: datetime,
) -> PrincipalAttributes:
    if directory is None:
        return build_principal(uid=principal.uid, now=now, role=principal.role)
    membership = await directory.by_uid(principal.uid)
    org_unit = None
    if membership is not None:
        org_unit = await directory.get(membership.org_unit_id)
    grants = await directory.active_grants(principal.uid, now)
    clearances = await directory.active_clearances(principal.uid, now)
    return build_principal(
        uid=principal.uid,
        now=now,
        role=principal.role,
        org_unit=org_unit,
        membership=membership,
        grants=grants,
        clearances=clearances,
    )


def build_task_resource(
    payload: TaskSubmitRequest,
    tenant: Tenant | None,
    data: PolicyData,
) -> ResourceAttributes:
    params = payload.params if isinstance(payload.params, dict) else {}
    template_id = payload.template_id
    requested = (
        getattr(payload, "clearance", None)
        or getattr(payload, "data_level", None)
        or params.get("clearance")
        or params.get("data_level")
    )
    level = _data_level(requested, template_id, data)
    workflow_id = getattr(payload, "workflow_id", None)
    if workflow_id:
        # PEP-1 must see the same floor the submit path will persist; otherwise
        # a policy that denies L3/L4 could be bypassed by omitting data_level.
        from services.apiserver.template_support import get_workflow_catalog

        workflow = get_workflow_catalog().get(str(workflow_id))
        workflow_level = DataLevel(str(workflow.clearance))
        if workflow_level.rank > level.rank:
            level = workflow_level
    project = params.get("project_id") or (
        data.template_projects.get(template_id) if template_id else None
    )
    return ResourceAttributes(
        kind="task",
        owner_bu=tenant.bu if tenant is not None else None,
        project=project,
        data_level=level,
        zone=getattr(payload, "zone", None) or params.get("zone"),
        export_controlled=bool(params.get("export_controlled", False)),
        eccn=params.get("eccn"),
        need_to_know=bool(params.get("need_to_know", False)),
        template_id=template_id,
        trust_level=params.get("trust_level", "untrusted"),
    )


def _data_level(value, template_id: str | None, data: PolicyData) -> DataLevel:
    """Resolve the PEP-1 classification exactly like the persisted task row.

    Invalid caller values now fail closed (400) instead of silently becoming
    L2, and a template baseline can never be downgraded by request params.
    """

    return resolve_data_level(value, template_id, data)


class SubmissionPolicyGuard:
    """PEP-1 guard invoked before a task row is created."""

    def __init__(
        self,
        client: PolicyClient,
        *,
        directory=None,
        audit: AuditService | None = None,
    ) -> None:
        self._client = client
        self._directory = directory
        self._audit = audit

    async def check(
        self,
        *,
        principal: Principal,
        payload: TaskSubmitRequest,
        tenant: Tenant | None,
        now: datetime,
    ) -> Decision:
        subject = await resolve_subject(
            principal, directory=self._directory, now=now
        )
        request = DecisionRequest(
            request_id=uuid.uuid4().hex,
            operation=Operations.TASK_SUBMIT,
            subject=subject,
            resource=build_task_resource(payload, tenant, self._client.data),
            action=ActionAttributes(
                operation=Operations.TASK_SUBMIT,
                task_type=payload.task_type.value,
            ),
            context=ContextAttributes(window_open=True, headroom=1.0, request_ts=now),
        )
        return await self._client.decide(request, pep="pep-1")

    async def audit_denial(
        self,
        *,
        decision: Decision,
        principal: Principal,
        tenant_id: str,
        request_id: str,
        now: datetime,
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            tenant_id=tenant_id,
            actor=principal.uid,
            action="policy.denied",
            resource_type="task",
            resource_id=decision.decision_id,
            payload={
                "operation": Operations.TASK_SUBMIT,
                "policy_id": decision.policy_id,
                "policy_version": decision.policy_version,
                "reason": decision.reason,
                "hard_deny": decision.hard_deny,
                "request_id": request_id,
            },
            request_id=request_id,
            ip=None,
        )


def get_submission_guard(request: Request) -> SubmissionPolicyGuard | None:
    configured = getattr(request.app.state, "submission_guard", None)
    if configured is not None:
        return configured
    client = get_policy_client(request)
    if client is None:
        return None
    return SubmissionPolicyGuard(
        client,
        directory=get_org_directory(request),
        audit=getattr(request.app.state, "audit_service", None),
    )


async def enforce_submission_policy(
    guard: SubmissionPolicyGuard | None,
    *,
    principal: Principal,
    payload: TaskSubmitRequest,
    tenant: Tenant | None,
    now: datetime,
    request_id: str,
) -> Decision | None:
    """Shared PEP-1 gate for REST and MCP submission paths.

    Returns the denial decision (already audited) or ``None`` when allowed.
    A missing guard means policy is explicitly disabled for this assembly.
    """

    if guard is None or tenant is None:
        return None
    decision = await guard.check(
        principal=principal, payload=payload, tenant=tenant, now=now
    )
    if decision.allowed:
        return None
    await guard.audit_denial(
        decision=decision,
        principal=principal,
        tenant_id=tenant.id,
        request_id=request_id,
        now=now,
    )
    return decision


def policy_error_code(decision: Decision) -> str:
    if decision.reason == "export_control_denied":
        return "export_control_denied"
    return "policy_denied"


def can_view_subject(principal: Principal, uid: str) -> bool:
    return principal.uid == uid or principal.role in _ADMIN_ROLES