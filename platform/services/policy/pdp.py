"""OPA-style policy decision point (default deny, hard denies first).

The rule table mirrors the Rego policy shipped in :mod:`services.policy.opa`.
Hard denies (disabled account, clearance, export control, zone, L4 egress)
are evaluated before RBAC/ABAC so no administrator role can override them.
"""

from __future__ import annotations

from typing import NamedTuple

from services.policy.bundle import BundleStore, PolicyData
from tidal.authz import Decision, DecisionRequest, Operations, PolicyEngine
from tidal.org import DataLevel

_OPERATION_ROLES: dict[str, frozenset[str]] = {
    Operations.TASK_SUBMIT: frozenset(
        {"employee", "tenant-admin", "platform-admin"}
    ),
    Operations.TASK_SCHEDULE: frozenset(
        {"employee", "tenant-admin", "platform-admin"}
    ),
    Operations.DISTRIBUTION_DISPATCH: frozenset(
        {"employee", "tenant-admin", "platform-admin"}
    ),
    Operations.TOOL_CALL: frozenset({"employee", "tenant-admin", "platform-admin"}),
    Operations.CREDENTIAL_USE: frozenset(
        {"employee", "tenant-admin", "platform-admin"}
    ),
    Operations.DATA_READ: frozenset(
        {"employee", "tenant-admin", "platform-admin", "auditor"}
    ),
    Operations.EGRESS_CONNECT: frozenset(
        {"employee", "tenant-admin", "platform-admin"}
    ),
    Operations.ORG_MANAGE: frozenset({"tenant-admin", "platform-admin"}),
}

_OPERATION_KINDS: dict[str, frozenset[str]] = {
    Operations.TASK_SUBMIT: frozenset({"task"}),
    Operations.TASK_SCHEDULE: frozenset({"task"}),
    Operations.DISTRIBUTION_DISPATCH: frozenset({"distribution"}),
    Operations.TOOL_CALL: frozenset({"tool"}),
    Operations.CREDENTIAL_USE: frozenset({"credential"}),
    Operations.DATA_READ: frozenset({"data"}),
    Operations.EGRESS_CONNECT: frozenset({"data", "distribution"}),
    Operations.ORG_MANAGE: frozenset({"task"}),
}


class _Failure(NamedTuple):
    policy_id: str
    reason: str
    hard: bool = False
    obligations: tuple[str, ...] = ()


class OpaStylePDP(PolicyEngine):
    """Deterministic, clock-free rule engine (clock lives in the request)."""

    def __init__(
        self,
        bundle_store: BundleStore | None = None,
        *,
        data: PolicyData | None = None,
    ) -> None:
        self._store = bundle_store or BundleStore()
        self._data_override = data

    @property
    def policy_version(self) -> str:
        return self._store.version

    def _data(self) -> PolicyData:
        return self._data_override if self._data_override is not None else self._store.data

    async def decide(self, req: DecisionRequest) -> Decision:
        data = self._data()
        failure = _hard_failure(req, data)
        if failure is not None:
            return _decision(req, failure, self.policy_version)
        failure = _soft_failure(req, data)
        if failure is not None:
            return _decision(req, failure, self.policy_version)
        obligations = _obligations(req)
        return Decision(
            allowed=True,
            policy_version=self.policy_version,
            policy_id="default.allow",
            reason="allowed",
            obligations=obligations,
        )


def _decision(req: DecisionRequest, failure: _Failure, version: str) -> Decision:
    return Decision(
        allowed=False,
        policy_version=version,
        policy_id=failure.policy_id,
        reason=failure.reason,
        obligations=failure.obligations,
        hard_deny=failure.hard,
    )


def _hard_failure(req: DecisionRequest, data: PolicyData) -> _Failure | None:
    subject = req.subject
    resource = req.resource
    if subject.status == "terminated":
        return _Failure("hard.account_disabled", "account_disabled", hard=True)
    if subject.status == "suspended":
        return _Failure("hard.account_suspended", "account_suspended", hard=True)
    if not subject.has_clearance(resource.data_level):
        return _Failure(
            "hard.clearance_insufficient", "clearance_insufficient", hard=True
        )
    export = _export_failure(req, data)
    if export is not None:
        return export
    if resource.zone in {"Z3", "Z4"} and req.context.ip_zone != resource.zone:
        return _Failure("hard.zone_mismatch", "zone_mismatch", hard=True)
    if (
        resource.data_level is DataLevel.L4
        and req.operation in {Operations.DISTRIBUTION_DISPATCH, Operations.EGRESS_CONNECT}
    ):
        return _Failure("hard.l4_no_egress", "l4_no_egress", hard=True)
    if req.operation is Operations.EGRESS_CONNECT and _egress_denied(req, data):
        return _Failure("hard.egress_denied", "egress_denied", hard=True)
    return None


def _export_failure(req: DecisionRequest, data: PolicyData) -> _Failure | None:
    resource = req.resource
    if not resource.export_controlled:
        return None
    subject = req.subject
    if not subject.export_license_ids:
        return _Failure(
            "hard.export_control", "export_control_denied", hard=True
        )
    if subject.nationality and subject.nationality.upper() in _upper_set(
        data.restricted_nationalities
    ):
        return _Failure(
            "hard.export_control", "export_control_denied", hard=True
        )
    destination = req.action.destination
    if destination and destination in data.restricted_destinations:
        return _Failure(
            "hard.export_control", "export_control_denied", hard=True
        )
    return None


def _egress_denied(req: DecisionRequest, data: PolicyData) -> bool:
    destination = req.action.destination
    if not destination or not data.allowed_egress_suffixes:
        return False
    return not any(
        destination.endswith(suffix) for suffix in data.allowed_egress_suffixes
    )


def _upper_set(values: frozenset[str]) -> frozenset[str]:
    return frozenset(value.upper() for value in values)


def _soft_failure(req: DecisionRequest, data: PolicyData) -> _Failure | None:
    if req.operation not in Operations.ALL:
        return _Failure("default.deny", "unsupported_operation")
    required = _OPERATION_ROLES.get(req.operation)
    if required is None or not req.subject.rbac_allows(required):
        return _Failure("rbac.role_required", "role_required")
    kinds = _OPERATION_KINDS.get(req.operation, frozenset())
    if req.resource.kind not in kinds:
        return _Failure("resource.kind_mismatch", "resource_kind_mismatch")
    failure = _project_failure(req)
    if failure is not None:
        return failure
    if (
        req.resource.zone in {"Z1", "Z2"}
        and req.context.ip_zone is not None
        and req.context.ip_zone != req.resource.zone
    ):
        return _Failure("abac.zone", "zone_mismatch", obligations=("audit:zone",))
    return _action_failure(req, data)


def _project_failure(req: DecisionRequest) -> _Failure | None:
    resource = req.resource
    if resource.project is not None:
        granted = resource.project in req.subject.projects
        same_bu = (
            resource.owner_bu is not None
            and resource.owner_bu == req.subject.bu
            and not resource.need_to_know
        )
        if not granted and not same_bu:
            return _Failure("abac.project_scope", "project_not_granted")
    if resource.need_to_know and (
        resource.project is None or resource.project not in req.subject.need_to_know
    ):
        return _Failure("abac.need_to_know", "need_to_know_missing")
    return None


def _action_failure(req: DecisionRequest, data: PolicyData) -> _Failure | None:
    operation = req.operation
    action = req.action
    resource = req.resource
    if (
        operation in {Operations.TASK_SUBMIT, Operations.TASK_SCHEDULE}
        and not action.task_type
    ):
        return _Failure("action.task_submit", "invalid_request")
    if operation is Operations.TASK_SCHEDULE:
        if not req.context.window_open:
            return _Failure("action.task_schedule", "window_closed")
        if req.context.headroom < data.min_headroom:
            return _Failure("action.task_schedule", "insufficient_headroom")
    if (
        operation in {Operations.DISTRIBUTION_DISPATCH, Operations.EGRESS_CONNECT}
        and not action.destination
    ):
        return _Failure("action.destination", "destination_required")
    if operation in {Operations.TOOL_CALL, Operations.CREDENTIAL_USE}:
        if not action.tool:
            return _Failure("action.tool", "tool_required")
        if data.allowed_tools and action.tool not in data.allowed_tools:
            return _Failure("action.tool", "tool_not_allowed")
    if operation is Operations.DATA_READ and action.write:
        return _Failure("action.data_read", "read_only_violation")
    if operation is Operations.ORG_MANAGE and (
        "platform-admin" not in req.subject.roles
        and resource.owner_bu is not None
        and req.subject.bu
        and resource.owner_bu != req.subject.bu
    ):
        return _Failure("action.org_manage", "cross_bu_forbidden")
    return None


def _obligations(req: DecisionRequest) -> tuple[str, ...]:
    operation = req.operation
    resource = req.resource
    obligations: list[str] = []
    if operation is Operations.TASK_SUBMIT:
        obligations.append("audit:submit")
    elif operation is Operations.TASK_SCHEDULE:
        obligations.extend(("runtime_class:gvisor", "model_endpoint:internal"))
        obligations.append(
            "egress_profile:internal" if resource.data_level.rank >= 3 else "egress_profile:standard"
        )
        if resource.data_level is DataLevel.L4:
            obligations.append("node_pool:l4")
    elif operation is Operations.DISTRIBUTION_DISPATCH:
        obligations.extend(("draft_only", "watermark", "notify:team"))
    elif operation is Operations.TOOL_CALL:
        obligations.extend(("audit:tool", "constraints:enforced"))
    elif operation is Operations.CREDENTIAL_USE:
        obligations.extend(("credential:scoped", "audit:credential", "no_inject_on_deny"))
    elif operation is Operations.EGRESS_CONNECT:
        obligations.extend(("dlp:scan", "audit:egress"))
    elif operation is Operations.DATA_READ:
        if resource.data_level.rank >= 3:
            obligations.append("mask_columns")
        if resource.data_level is DataLevel.L4:
            obligations.append("no_raw_export")
        if resource.need_to_know:
            obligations.append("row_filter")
    elif operation is Operations.ORG_MANAGE:
        obligations.append("audit:org")
    return tuple(dict.fromkeys(obligations))


__all__ = ["OpaStylePDP"]