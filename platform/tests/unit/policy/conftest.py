"""Shared fixtures for E1 policy tests."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from services.policy.bundle import PolicyBundle, PolicyData, bundle_digest
from tests.conftest import FIXED_NOW
from tidal.authz import (
    ActionAttributes,
    ContextAttributes,
    DecisionRequest,
    Operations,
    ResourceAttributes,
)
from tidal.org import DataLevel, PrincipalAttributes

NOW = FIXED_NOW
_KIND = {
    Operations.TASK_SUBMIT: "task",
    Operations.TASK_SCHEDULE: "task",
    Operations.DISTRIBUTION_DISPATCH: "distribution",
    Operations.TOOL_CALL: "tool",
    Operations.CREDENTIAL_USE: "credential",
    Operations.DATA_READ: "data",
    Operations.EGRESS_CONNECT: "data",
    Operations.ORG_MANAGE: "task",
}


class FakeVerifier:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.seen: list[str] = []

    def verify(self, bundle: PolicyBundle) -> bool:
        self.seen.append(bundle.version)
        return self.result


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture
def subject() -> PrincipalAttributes:
    return PrincipalAttributes(
        uid="u-1",
        org_path="group/bu-auto/div-power/dept-battery",
        bu="bu-auto",
        division="div-power",
        department="dept-battery",
        roles=frozenset({"employee"}),
        clearance=DataLevel.L3,
        projects=frozenset({"p-battery"}),
        need_to_know=frozenset({"p-battery"}),
        export_license_ids=frozenset({"ECCN-1"}),
        nationality="CN",
        residency="CN-SH",
        status="active",
    )


def make_bundle(
    *,
    version: str = "2026.11.20-1",
    data: PolicyData | None = None,
    signed: bool = True,
    signature: str | None = "sig",
    issued_at: datetime | None = None,
    expires_at: datetime | None = None,
    digest: str | None = None,
    rego: str = "package tidal.authz",
) -> PolicyBundle:
    policy_data = data or PolicyData()
    return PolicyBundle(
        version=version,
        digest=digest if digest is not None else bundle_digest(version, rego, policy_data),
        signed=signed,
        signature=signature if signed else None,
        issued_at=issued_at or NOW - timedelta(minutes=5),
        expires_at=expires_at or NOW + timedelta(days=1),
        rego=rego,
        data=policy_data,
    )


def make_request(
    operation: str,
    *,
    subject: PrincipalAttributes | None = None,
    resource: dict | None = None,
    action: dict | None = None,
    context: dict | None = None,
) -> DecisionRequest:
    if subject is None:
        subject = PrincipalAttributes(
            uid="u-1",
            bu="bu-auto",
            roles=frozenset({"employee"}),
            clearance=DataLevel.L3,
            projects=frozenset({"p-battery"}),
            need_to_know=frozenset({"p-battery"}),
            status="active",
        )
    resource_data = {
        "kind": _KIND[operation],
        "owner_bu": "bu-auto",
        "project": None,
        "data_level": DataLevel.L2,
        "zone": None,
        "export_controlled": False,
        "eccn": None,
        "need_to_know": False,
        "template_id": "tpl-code",
        "trust_level": "untrusted",
    }
    resource_data.update(resource or {})
    action_data = {
        "operation": operation,
        "task_type": "code_dev"
        if operation in {Operations.TASK_SUBMIT, Operations.TASK_SCHEDULE}
        else None,
        "tool": None,
    }
    action_data.update(action or {})
    context_data = {
        "window_open": True,
        "headroom": 1.0,
        "ip_zone": "Z2",
        "device_posture": "managed",
        "risk_score": 0,
        "request_ts": NOW,
    }
    context_data.update(context or {})
    return DecisionRequest(
        request_id="req-1",
        operation=operation,
        subject=subject,
        resource=ResourceAttributes(**resource_data),
        action=ActionAttributes(**action_data),
        context=ContextAttributes(**context_data),
    )