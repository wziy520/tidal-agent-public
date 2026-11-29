"""Four decision points: admission, distribution, credential use, egress."""

from __future__ import annotations

import pytest

from services.distributor.authz_gate import DistributionPolicyGate
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.policy.bundle import BundleStore, PolicyData
from services.policy.pdp import OpaStylePDP
from services.policy.peps import (
    decide_admission,
    decide_credential_use,
    decide_data_read,
    decide_distribution,
    decide_egress,
    decide_scheduling,
    decide_tool_call,
    enforce,
)
from tests.unit.policy.conftest import FakeVerifier, make_bundle
from tidal.authz import Decision, PolicyDeniedError
from tidal.org import DataLevel


def _pdp(data: PolicyData | None = None) -> OpaStylePDP:
    store = BundleStore()
    store.install(
        make_bundle(data=data or PolicyData()),
        now=make_bundle().issued_at,
        verifier=FakeVerifier(),
    )
    return OpaStylePDP(store)


@pytest.mark.asyncio
async def test_pep1_admission__cross_bu_denied(subject):
    pdp = _pdp()
    allowed = await decide_admission(
        pdp, subject=subject, task_type="code_dev", project="p-battery"
    )
    assert allowed.allowed
    denied = await decide_admission(
        pdp,
        subject=subject,
        task_type="code_dev",
        project="p-other",
        owner_bu="bu-other",
    )
    assert not denied.allowed
    assert denied.reason == "project_not_granted"


@pytest.mark.asyncio
async def test_pep_distribution__export_control_hard_denied(subject):
    pdp = _pdp()
    unlicensed = subject.model_copy(update={"export_license_ids": frozenset()})
    denied = await decide_distribution(
        pdp,
        subject=unlicensed,
        destination="git.corp.internal",
        export_controlled=True,
    )
    assert denied.hard_deny
    assert denied.reason == "export_control_denied"
    allowed = await decide_distribution(
        pdp, subject=subject, destination="git.corp.internal"
    )
    assert allowed.allowed
    assert "draft_only" in allowed.obligations


@pytest.mark.asyncio
async def test_pep3_credential__needs_project_grant(subject):
    pdp = _pdp()
    denied = await decide_credential_use(
        pdp,
        subject=subject,
        tool="git.mr.read",
        credential_project="p-other",
        owner_bu="bu-other",
    )
    assert not denied.allowed
    allowed = await decide_credential_use(
        pdp,
        subject=subject,
        tool="git.mr.read",
        credential_project="p-battery",
    )
    assert allowed.allowed
    assert "no_inject_on_deny" in allowed.obligations


@pytest.mark.asyncio
async def test_pep4_egress__hard_denies_l4_and_external_destination(subject):
    data = PolicyData(allowed_egress_suffixes=frozenset({".corp.internal"}))
    pdp = _pdp(data)
    l4_subject = subject.model_copy(update={"clearance": DataLevel.L4})
    l4 = await decide_egress(
        pdp,
        subject=l4_subject,
        destination="model.corp.internal",
        data_level=DataLevel.L4,
    )
    assert l4.hard_deny
    assert l4.reason == "l4_no_egress"
    external = await decide_egress(
        pdp, subject=subject, destination="api.external.example"
    )
    assert external.hard_deny
    assert external.reason == "egress_denied"
    internal = await decide_egress(
        pdp, subject=subject, destination="model.corp.internal"
    )
    assert internal.allowed


@pytest.mark.asyncio
async def test_pep2_scheduling__window_closed_is_queue_signal(subject):
    pdp = _pdp()
    decision = await decide_scheduling(
        pdp, subject=subject, task_type="code_dev", window_open=False
    )
    assert not decision.allowed
    assert decision.reason == "window_closed"
    assert not decision.hard_deny


@pytest.mark.asyncio
async def test_data_read_and_tool_call_obligations(subject):
    pdp = _pdp()
    read = await decide_data_read(
        pdp, subject=subject, data_level=DataLevel.L3, project="p-battery"
    )
    assert read.allowed
    assert "mask_columns" in read.obligations
    tool = await decide_tool_call(
        pdp, subject=subject, tool="git.mr.read", project="p-battery"
    )
    assert tool.allowed
    assert "constraints:enforced" in tool.obligations


def test_enforce__raises_typed_error(subject):
    from tidal.authz import Decision

    decision = Decision(
        allowed=False,
        reason="export_control_denied",
        hard_deny=True,
    )
    with pytest.raises(PolicyDeniedError) as excinfo:
        enforce(decision)
    assert excinfo.value.code == "export_control_denied"
    assert excinfo.value.http_status == 403
    assert excinfo.value.decision.hard_deny


def test_policy_denied_maps_to_http_403_code():
    from services.apiserver.error_mapping import map_tidal_error

    decision = Decision(
        allowed=False, reason="export_control_denied", hard_deny=True
    )
    status, code, _ = map_tidal_error(PolicyDeniedError(decision))
    assert status == 403
    assert code == "EXPORT_CONTROL_DENIED"


@pytest.mark.asyncio
async def test_mcp_and_distributor_gates(subject):
    pdp = _pdp()
    tool_gate = ToolPolicyGate(pdp)
    allowed = await tool_gate.check_tool(
        subject=subject, tool="git.mr.read", project="p-battery"
    )
    assert allowed.allowed
    denied = await tool_gate.check_credential(
        subject=subject,
        tool="git.mr.read",
        credential_project="p-other",
        owner_bu="bu-other",
    )
    assert not denied.allowed
    gate = DistributionPolicyGate(pdp)
    unlicensed = subject.model_copy(update={"export_license_ids": frozenset()})
    blocked = await gate.check(
        subject=unlicensed,
        destination="git.corp.internal",
        export_controlled=True,
    )
    assert blocked.hard_deny