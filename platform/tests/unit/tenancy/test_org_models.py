"""OrgUnit/Membership/Grant/Clearance validation and principal building."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tests.conftest import FIXED_NOW, make_task
from tests.unit.tenancy.conftest import make_unit
from tidal.errors import ValidationError
from tidal.models import Tenant, TenantQuota
from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
    PrincipalAttributes,
    ProjectGrant,
    validate_org_tree,
)
from tidal.principal import build_principal
from tidal.tenancy import (
    NamespacePoolConfig,
    TenantLayer,
    dedicated_namespace,
    dedicated_namespace_spec,
    execution_namespace,
    governance_namespace,
    namespace_spec_for_unit,
    requires_dedicated_namespace,
    sanitize_code,
    task_network_policy_name,
    task_service_account,
)

NOW = FIXED_NOW


def _grant(**overrides) -> ProjectGrant:
    data = {
        "uid": "u-1",
        "project_id": "p-battery",
        "role": "contributor",
        "data_levels": frozenset({DataLevel.L2, DataLevel.L3}),
        "need_to_know": True,
        "sponsor": "sponsor-1",
        "expires_at": NOW + timedelta(days=30),
    }
    data.update(overrides)
    return ProjectGrant(**data)


def _clearance(**overrides) -> Clearance:
    data = {
        "uid": "u-1",
        "level": DataLevel.L3,
        "scope": "battery",
        "basis": "security-review",
        "reviewed_at": NOW - timedelta(days=1),
        "expires_at": NOW + timedelta(days=90),
    }
    data.update(overrides)
    return Clearance(**data)


def test_org_unit__path_helpers(org_units):
    group, bu, division, dept, section = org_units
    assert dept.depth == 4
    assert section.code == "sec-cell"
    assert group.is_ancestor_of(section)
    assert division.is_ancestor_of(dept)
    assert not dept.is_ancestor_of(division)
    assert section.is_descendant_of(bu)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "x", "parent_id": "x", "kind": OrgKind.DEPT, "name": "x", "path": "x"},
        {"id": "x", "parent_id": "p", "kind": OrgKind.DEPT, "name": "x", "path": "x"},
        {"id": "x", "parent_id": None, "kind": OrgKind.GROUP, "name": "x", "path": "a/b"},
        {"id": "x", "parent_id": "p", "kind": OrgKind.DEPT, "name": "x", "path": "a/../b"},
        {"id": "x", "parent_id": "p", "kind": OrgKind.DEPT, "name": "x", "path": "a//b"},
    ],
)
def test_org_unit__invalid_paths_rejected(kwargs):
    with pytest.raises(PydanticValidationError):
        OrgUnit(**kwargs)


def test_org_unit__frozen(org_units):
    with pytest.raises(PydanticValidationError):
        org_units[0].name = "changed"  # type: ignore[misc]
    archived = org_units[0].with_status("archived")
    assert archived.status == "archived"
    assert org_units[0].status == "active"


def test_validate_org_tree__valid(org_units):
    validate_org_tree(org_units)


def test_validate_org_tree__illegal_kind(org_units):
    group = org_units[0]
    bad = make_unit("sec-bad", parent=group, kind=OrgKind.SECTION)
    with pytest.raises(ValidationError, match="not allowed"):
        validate_org_tree((*org_units, bad))


def test_validate_org_tree__path_mismatch(org_units):
    group = org_units[0]
    bad = make_unit("bu-x", parent=group, kind=OrgKind.BU, path="group2/bu-x")
    with pytest.raises(ValidationError, match="does not match"):
        validate_org_tree((*org_units, bad))


def test_validate_org_tree__missing_parent(org_units):
    orphan = OrgUnit(
        id="bu-x",
        parent_id="missing",
        kind=OrgKind.BU,
        name="bu-x",
        path="group2/bu-x",
    )
    with pytest.raises(ValidationError, match="missing parent"):
        validate_org_tree((*org_units, orphan))


def test_validate_org_tree__duplicate_and_cycle(org_units):
    with pytest.raises(ValidationError, match="duplicate"):
        validate_org_tree((*org_units, org_units[0]))
    first = make_unit("a", kind=OrgKind.GROUP)
    second = make_unit("b", parent=first, kind=OrgKind.BU, path="a/b")
    first_cycle = first.model_copy(update={"parent_id": "b", "path": "a/b/a"})
    with pytest.raises(ValidationError, match="cycle"):
        validate_org_tree((first_cycle, second))


def test_membership__validity_window():
    membership = Membership(
        uid="u-1",
        org_unit_id="dept-1",
        title="engineer",
        valid_from=NOW - timedelta(days=1),
        valid_to=NOW + timedelta(days=1),
    )
    assert membership.is_active(NOW)
    assert not membership.is_active(NOW + timedelta(days=2))
    with pytest.raises(PydanticValidationError):
        Membership(
            uid="u-1",
            org_unit_id="dept-1",
            valid_from=NOW,
            valid_to=NOW,
        )


def test_membership__status_transitions_are_copies():
    membership = Membership(
        uid="u-1", org_unit_id="dept-1", valid_from=NOW - timedelta(days=1)
    )
    suspended = membership.with_status("suspended")
    terminated = membership.with_status("terminated", now=NOW)
    assert suspended.status == "suspended"
    assert suspended is not membership
    assert terminated.status == "terminated"
    assert terminated.valid_to == NOW
    assert membership.status == "active"


def test_grant__expiry_and_scope():
    grant = _grant()
    assert grant.is_active(NOW)
    assert not grant.is_active(NOW + timedelta(days=31))
    assert grant.covers(DataLevel.L3)
    assert not grant.covers(DataLevel.L4)
    assert grant.allows(DataLevel.L2, write=True)
    viewer = _grant(role="viewer")
    assert not viewer.allows(DataLevel.L2, write=True)
    revoked = grant.revoked(NOW)
    assert not revoked.is_active(NOW)


def test_grant__requires_at_least_one_level():
    with pytest.raises(PydanticValidationError):
        _grant(data_levels=frozenset())


def test_clearance__covers_and_expiry():
    clearance = _clearance()
    assert clearance.covers(DataLevel.L2)
    assert clearance.covers(DataLevel.L3)
    assert not clearance.covers(DataLevel.L4)
    assert not clearance.is_active(NOW + timedelta(days=91))
    with pytest.raises(PydanticValidationError):
        _clearance(expires_at=NOW - timedelta(days=2))


def test_build_principal__derives_org_and_max_clearance(org_units):
    _, _, _, dept, _ = org_units
    membership = Membership(
        uid="u-1",
        org_unit_id=dept.id,
        title="engineer",
        valid_from=NOW - timedelta(days=1),
    )
    granted = _grant()
    expired = _grant(project_id="p-old", expires_at=NOW - timedelta(days=1))
    principal = build_principal(
        uid="u-1",
        now=NOW,
        role="employee",
        org_unit=dept,
        membership=membership,
        grants=[granted, expired],
        clearances=[
            _clearance(level=DataLevel.L2, scope="a"),
            _clearance(level=DataLevel.L3, scope="b"),
        ],
    )
    assert principal.org_path == "group/bu-auto/div-power/dept-battery"
    assert principal.bu == "bu-auto"
    assert principal.division == "div-power"
    assert principal.department == "dept-battery"
    assert principal.clearance is DataLevel.L3
    assert principal.projects == frozenset({"p-battery"})
    assert principal.need_to_know == frozenset({"p-battery"})
    assert principal.status == "active"
    assert principal.rbac_allows(frozenset({"employee"}))
    assert principal.has_clearance(DataLevel.L3)


def test_build_principal__status_follows_membership():
    suspended = Membership(
        uid="u-1",
        org_unit_id="dept-1",
        valid_from=NOW - timedelta(days=1),
        status="suspended",
    )
    terminated = suspended.with_status("terminated", now=NOW)
    assert build_principal(uid="u-1", now=NOW, membership=suspended).status == "suspended"
    assert (
        build_principal(uid="u-1", now=NOW, membership=terminated).status
        == "terminated"
    )
    # P1-3: no membership row means no active employment relationship (fail closed).
    assert build_principal(uid="u-1", now=NOW).status == "suspended"


def test_data_level__rank_helpers():
    assert DataLevel.L1.rank == 1
    assert DataLevel.L4.rank == 4
    assert DataLevel.from_rank(0) is DataLevel.L1
    assert DataLevel.from_rank(9) is DataLevel.L4


def test_additive_models__old_construction_unchanged():
    task = make_task()
    assert task.data_level is DataLevel.L2
    assert task.org_unit_id is None
    assert task.project_id is None
    assert task.zone is None
    with_level = task.model_copy(update={"data_level": DataLevel.L3})
    assert with_level.data_level is DataLevel.L3
    tenant = Tenant(
        id="t-1",
        owner_uid="u-1",
        display_name="tenant",
        namespace="tidal-u-u-1",
        quota=TenantQuota(),
        created_at=NOW,
    )
    assert tenant.kind == "employee"
    assert tenant.org_unit_id is None
    assert tenant.quota.storage_gb == 0.0
    assert tenant.quota.mcp_calls_per_day == 0
    assert tenant.quota.egress_gb == 0.0
    org_tenant = tenant.model_copy(
        update={"kind": "org_unit", "bu": "bu-auto", "org_unit_id": "bu-auto"}
    )
    assert org_tenant.kind == "org_unit"
    assert org_tenant.bu == "bu-auto"


def test_tenancy__namespace_naming_and_labels(org_units):
    group, bu, _, dept, section = org_units
    assert governance_namespace(group) == "tidal-group-group"
    assert governance_namespace(bu) == "tidal-bu-bu-auto"
    assert execution_namespace(dept) == "tidal-dept-dept-battery"
    assert execution_namespace(section) == "tidal-team-sec-cell"
    with pytest.raises(ValueError):
        execution_namespace(bu)
    spec = namespace_spec_for_unit(
        dept, clearance=DataLevel.L3, export_controlled=True
    )
    assert spec.layer is TenantLayer.EXECUTION
    assert spec.bu == "bu-auto"
    assert spec.division == "div-power"
    assert spec.department == "dept-battery"
    labels = spec.labels()
    assert labels["tidal.io/org-path"] == dept.path
    assert labels["tidal.io/bu"] == "bu-auto"
    assert labels["tidal.io/clearance"] == "L3"
    assert labels["tidal.io/export-control"] == "true"
    assert labels["tidal.io/managed-by"] == "tidal"


def test_tenancy__dedicated_and_task_objects(org_units):
    dept = org_units[3]
    assert dedicated_namespace("UID_1") == "tidal-u-uid-1"
    spec = dedicated_namespace_spec("uid-1", org_unit=dept)
    assert spec.layer is TenantLayer.DEDICATED
    assert spec.clearance is DataLevel.L4
    assert requires_dedicated_namespace(DataLevel.L4)
    assert not requires_dedicated_namespace(DataLevel.L3)
    assert task_service_account("abcdef123456") == "task-abcdef12"
    assert task_network_policy_name("abcdef123456") == "task-abcdef12-netpol"
    assert sanitize_code("BU Auto!") == "bu-auto"


def test_tenancy__pool_config_bounds():
    with pytest.raises(PydanticValidationError):
        NamespacePoolConfig(min_warm=10, max_namespaces=5)
    config = NamespacePoolConfig(min_warm=0, max_namespaces=1)
    assert config.max_namespaces == 1


def test_principal_attributes__defaults():
    principal = PrincipalAttributes(uid="u-1")
    assert principal.clearance is DataLevel.L1
    assert principal.status == "active"
    assert not principal.rbac_allows(frozenset({"employee"}))
    assert not principal.has_clearance(DataLevel.L2)