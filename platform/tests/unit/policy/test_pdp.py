"""Decision table for the four PEPs and non-overridable hard denies."""

from __future__ import annotations

import pytest

from services.policy.bundle import BundleStore, PolicyData
from services.policy.pdp import OpaStylePDP
from tests.unit.policy.conftest import FakeVerifier, make_bundle, make_request
from tidal.authz import Operations
from tidal.org import DataLevel


def _pdp(data: PolicyData | None = None, version: str = "2026.11.20-1"):
    store = BundleStore()
    store.install(
        make_bundle(version=version, data=data or PolicyData()),
        now=make_request(Operations.TASK_SUBMIT).context.request_ts,
        verifier=FakeVerifier(),
    )
    return OpaStylePDP(store)


@pytest.mark.asyncio
async def test_task_submit__allowed_with_obligations_and_version():
    pdp = _pdp()
    decision = await pdp.decide(make_request(Operations.TASK_SUBMIT))
    assert decision.allowed
    assert decision.policy_id == "default.allow"
    assert decision.policy_version == "2026.11.20-1"
    assert decision.obligations == ("audit:submit",)
    assert not decision.hard_deny


@pytest.mark.asyncio
async def test_clearance_insufficient__hard_deny_even_for_admin(subject):
    admin = subject.model_copy(update={"roles": frozenset({"platform-admin"})})
    pdp = _pdp()
    decision = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=admin,
            resource={"data_level": DataLevel.L4},
        )
    )
    assert not decision.allowed
    assert decision.hard_deny
    assert decision.reason == "clearance_insufficient"
    assert decision.policy_id == "hard.clearance_insufficient"


@pytest.mark.asyncio
async def test_disabled_accounts__hard_deny(subject):
    pdp = _pdp()
    for status in ("terminated", "suspended"):
        decision = await pdp.decide(
            make_request(
                Operations.TASK_SUBMIT,
                subject=subject.model_copy(update={"status": status}),
            )
        )
        assert not decision.allowed
        assert decision.hard_deny
        assert decision.reason in {"account_disabled", "account_suspended"}


@pytest.mark.asyncio
async def test_export_control__hard_deny_without_license(subject):
    pdp = _pdp()
    decision = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject.model_copy(
                update={
                    "roles": frozenset({"platform-admin"}),
                    "export_license_ids": frozenset(),
                }
            ),
            resource={"export_controlled": True, "eccn": "3A001"},
        )
    )
    assert not decision.allowed
    assert decision.hard_deny
    assert decision.reason == "export_control_denied"


@pytest.mark.asyncio
async def test_export_control__restricted_nationality_and_destination(subject):
    pdp = _pdp(
        PolicyData(
            restricted_nationalities=frozenset({"CN"}),
            restricted_destinations=frozenset({"git.external.example"}),
        )
    )
    nationality = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"export_controlled": True},
        )
    )
    assert nationality.hard_deny
    destination = await pdp.decide(
        make_request(
            Operations.DISTRIBUTION_DISPATCH,
            subject=subject,
            resource={"export_controlled": True},
            action={"destination": "git.external.example"},
        )
    )
    assert destination.hard_deny
    assert destination.reason == "export_control_denied"


@pytest.mark.asyncio
async def test_export_control__licensed_domestic_access_allowed(subject):
    pdp = _pdp(PolicyData(restricted_nationalities=frozenset({"XX"})))
    decision = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"export_controlled": True, "eccn": "3A001"},
        )
    )
    assert decision.allowed


@pytest.mark.asyncio
async def test_zone_mismatch__z3_hard_deny_and_matching_zone_allows(subject):
    pdp = _pdp()
    denied = await pdp.decide(
        make_request(
            Operations.DATA_READ,
            subject=subject,
            resource={"kind": "data", "zone": "Z3"},
            context={"ip_zone": "Z2"},
        )
    )
    assert denied.hard_deny
    assert denied.reason == "zone_mismatch"
    allowed = await pdp.decide(
        make_request(
            Operations.DATA_READ,
            subject=subject,
            resource={"kind": "data", "zone": "Z3"},
            context={"ip_zone": "Z3"},
        )
    )
    assert allowed.allowed


@pytest.mark.asyncio
async def test_l4_cannot_distribute_or_egress(subject):
    pdp = _pdp()
    l4_subject = subject.model_copy(update={"clearance": DataLevel.L4})
    for operation in (
        Operations.DISTRIBUTION_DISPATCH,
        Operations.EGRESS_CONNECT,
    ):
        decision = await pdp.decide(
            make_request(
                operation,
                subject=l4_subject,
                resource={"data_level": DataLevel.L4},
                action={"destination": "git.corp.internal"},
            )
        )
        assert decision.hard_deny
        assert decision.reason == "l4_no_egress"


@pytest.mark.asyncio
async def test_egress_allowlist(subject):
    data = PolicyData(allowed_egress_suffixes=frozenset({".corp.internal"}))
    pdp = _pdp(data)
    denied = await pdp.decide(
        make_request(
            Operations.EGRESS_CONNECT,
            subject=subject,
            action={"destination": "api.external.example"},
        )
    )
    assert denied.hard_deny
    assert denied.reason == "egress_denied"
    allowed = await pdp.decide(
        make_request(
            Operations.EGRESS_CONNECT,
            subject=subject,
            action={"destination": "model.corp.internal"},
        )
    )
    assert allowed.allowed
    assert "dlp:scan" in allowed.obligations


@pytest.mark.asyncio
async def test_cross_bu_project_requires_grant(subject):
    pdp = _pdp()
    denied = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"project": "p-other", "owner_bu": "bu-other"},
        )
    )
    assert not denied.allowed
    assert denied.reason == "project_not_granted"
    same_bu = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"project": "p-auto", "owner_bu": "bu-auto"},
        )
    )
    assert same_bu.allowed


@pytest.mark.asyncio
async def test_need_to_know_requires_explicit_grant(subject):
    pdp = _pdp()
    denied = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject.model_copy(update={"need_to_know": frozenset()}),
            resource={"project": "p-battery", "need_to_know": True},
        )
    )
    assert not denied.allowed
    assert denied.reason == "need_to_know_missing"
    allowed = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"project": "p-battery", "need_to_know": True},
        )
    )
    assert allowed.allowed


@pytest.mark.asyncio
async def test_rbac_overlay__auditor_reads_but_cannot_submit(subject):
    pdp = _pdp()
    auditor = subject.model_copy(update={"roles": frozenset({"auditor"})})
    denied = await pdp.decide(
        make_request(Operations.TASK_SUBMIT, subject=auditor)
    )
    assert not denied.allowed
    assert denied.reason == "role_required"
    read = await pdp.decide(
        make_request(
            Operations.DATA_READ,
            subject=auditor,
            resource={"kind": "data", "data_level": DataLevel.L3},
        )
    )
    assert read.allowed
    assert "mask_columns" in read.obligations


@pytest.mark.asyncio
async def test_unknown_operation_and_kind_mismatch(subject):
    pdp = _pdp()
    unknown = await pdp.decide(
        make_request(Operations.TASK_SUBMIT).model_copy(
            update={"operation": "task.teleport"}
        )
    )
    assert not unknown.allowed
    assert unknown.reason == "unsupported_operation"
    mismatch = await pdp.decide(
        make_request(
            Operations.TOOL_CALL,
            subject=subject,
            resource={"kind": "task"},
            action={"tool": "git.mr.read"},
        )
    )
    assert not mismatch.allowed
    assert mismatch.reason == "resource_kind_mismatch"


@pytest.mark.asyncio
async def test_action_requirements(subject):
    pdp = _pdp()
    missing_task_type = await pdp.decide(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            action={"task_type": None},
        )
    )
    assert missing_task_type.reason == "invalid_request"
    no_destination = await pdp.decide(
        make_request(Operations.DISTRIBUTION_DISPATCH, subject=subject)
    )
    assert no_destination.reason == "destination_required"
    no_tool = await pdp.decide(
        make_request(Operations.TOOL_CALL, subject=subject)
    )
    assert no_tool.reason == "tool_required"
    write_read = await pdp.decide(
        make_request(
            Operations.DATA_READ,
            subject=subject,
            resource={"kind": "data"},
            action={"write": True},
        )
    )
    assert write_read.reason == "read_only_violation"


@pytest.mark.asyncio
async def test_tool_allowlist(subject):
    pdp = _pdp(PolicyData(allowed_tools=frozenset({"git.mr.read"})))
    denied = await pdp.decide(
        make_request(
            Operations.TOOL_CALL,
            subject=subject,
            action={"tool": "erp.cost.read"},
        )
    )
    assert denied.reason == "tool_not_allowed"
    allowed = await pdp.decide(
        make_request(
            Operations.TOOL_CALL,
            subject=subject,
            action={"tool": "git.mr.read"},
        )
    )
    assert allowed.allowed
    assert "audit:tool" in allowed.obligations


@pytest.mark.asyncio
async def test_scheduling__window_and_headroom_and_obligations(subject):
    pdp = _pdp(PolicyData(min_headroom=0.3))
    closed = await pdp.decide(
        make_request(
            Operations.TASK_SCHEDULE,
            subject=subject,
            context={"window_open": False},
        )
    )
    assert closed.reason == "window_closed"
    low = await pdp.decide(
        make_request(
            Operations.TASK_SCHEDULE,
            subject=subject,
            context={"headroom": 0.1},
        )
    )
    assert low.reason == "insufficient_headroom"
    allowed = await pdp.decide(
        make_request(
            Operations.TASK_SCHEDULE,
            subject=subject.model_copy(update={"clearance": DataLevel.L4}),
            resource={"data_level": DataLevel.L4},
            context={"headroom": 0.8},
        )
    )
    assert allowed.allowed
    assert "node_pool:l4" in allowed.obligations
    assert "egress_profile:internal" in allowed.obligations


@pytest.mark.asyncio
async def test_org_manage__cross_bu_guard(subject):
    pdp = _pdp()
    tenant_admin = subject.model_copy(
        update={"roles": frozenset({"tenant-admin"})}
    )
    denied = await pdp.decide(
        make_request(
            Operations.ORG_MANAGE,
            subject=tenant_admin,
            resource={"owner_bu": "bu-other"},
        )
    )
    assert denied.reason == "cross_bu_forbidden"
    platform = subject.model_copy(
        update={"roles": frozenset({"platform-admin"})}
    )
    allowed = await pdp.decide(
        make_request(
            Operations.ORG_MANAGE,
            subject=platform,
            resource={"owner_bu": "bu-other"},
        )
    )
    assert allowed.allowed
    assert "audit:org" in allowed.obligations