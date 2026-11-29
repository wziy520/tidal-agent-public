"""Regression tests for clearance scoping and hierarchy labelling."""

from __future__ import annotations

from datetime import timedelta

from tidal.org import (
    ALLOWED_CHILD_KINDS,
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
)
from tidal.principal import build_principal
from tidal.tenancy import hierarchy_fields, namespace_spec_for_unit

from .test_org_models import NOW


def _clearance(level: DataLevel, scope: str, **overrides) -> Clearance:
    data = {
        "uid": "u-1",
        "level": level,
        "scope": scope,
        "basis": "review",
        "reviewed_at": NOW - timedelta(days=1),
        "expires_at": NOW + timedelta(days=30),
    }
    data.update(overrides)
    return Clearance(**data)


# --- P1-2: project-scoped clearance must not become global ---------------


def test_principal_keeps_scoped_clearance_map() -> None:
    principal = build_principal(
        uid="u-1",
        now=NOW,
        clearances=[
            _clearance(DataLevel.L4, "project-A"),
            _clearance(DataLevel.L2, "project-B"),
        ],
    )
    assert principal.clearance is DataLevel.L4  # legacy maximum
    assert principal.clearances == {
        "project-A": DataLevel.L4,
        "project-B": DataLevel.L2,
    }
    assert principal.has_clearance(DataLevel.L4, scope="project-A")
    assert not principal.has_clearance(DataLevel.L4, scope="project-B")
    assert principal.has_clearance(DataLevel.L2, scope="project-B")
    assert not principal.has_clearance(DataLevel.L3, scope="project-C")
    assert principal.clearance_for("project-C") is DataLevel.L1


def test_same_scope_keeps_the_highest_clearance() -> None:
    principal = build_principal(
        uid="u-1",
        now=NOW,
        clearances=[
            _clearance(DataLevel.L2, "project-A"),
            _clearance(DataLevel.L3, "project-A"),
        ],
    )
    assert principal.clearances["project-A"] is DataLevel.L3


# --- P2-13: pre-registered review is not active yet ----------------------


def test_clearance_not_yet_reviewed_is_inactive() -> None:
    pending = _clearance(
        DataLevel.L4,
        "project-A",
        reviewed_at=NOW + timedelta(days=1),
        expires_at=NOW + timedelta(days=30),
    )
    assert pending.is_active(NOW) is False
    principal = build_principal(uid="u-1", now=NOW, clearances=[pending])
    assert principal.clearance is DataLevel.L1


# --- P1-3: missing membership is fail-closed -----------------------------


def test_no_membership_is_suspended() -> None:
    assert build_principal(uid="u-1", now=NOW).status == "suspended"
    active = Membership(
        uid="u-1", org_unit_id="dept-1", valid_from=NOW - timedelta(days=1)
    )
    assert build_principal(uid="u-1", now=NOW, membership=active).status == "active"


# --- P2-15: skipped hierarchy levels do not mislabel the BU ---------------


def _unit(unit_id: str, kind: OrgKind, path: str, parent: str | None = None) -> OrgUnit:
    return OrgUnit(
        id=unit_id,
        parent_id=parent,
        kind=kind,
        name=unit_id,
        path=path,
    )


def test_hierarchy_fields_follow_kinds_not_positions() -> None:
    group = _unit("group", OrgKind.GROUP, "group")
    bg = _unit("bg", OrgKind.BG, "group/bg", "group")
    bu = _unit("bu-auto", OrgKind.BU, "group/bg/bu-auto", "bg")
    dept = _unit(
        "dept-battery",
        OrgKind.DEPT,
        "group/bg/bu-auto/dept-battery",
        "bu-auto",
    )
    assert hierarchy_fields(dept, (group, bg, bu)) == (
        "bu-auto",
        None,
        "dept-battery",
    )
    principal = build_principal(
        uid="u-1",
        now=NOW,
        org_unit=dept,
        org_unit_chain=(group, bg, bu),
        membership=Membership(
            uid="u-1", org_unit_id=dept.id, valid_from=NOW - timedelta(days=1)
        ),
    )
    assert principal.bu == "bu-auto"
    assert principal.department == "dept-battery"

    spec = namespace_spec_for_unit(dept, ancestors=(group, bg, bu))
    assert spec.bu == "bu-auto"
    assert spec.department == "dept-battery"


def test_group_bg_bu_path_stays_legal() -> None:
    assert OrgKind.BU in ALLOWED_CHILD_KINDS[OrgKind.BG]
    assert OrgKind.BG in ALLOWED_CHILD_KINDS[OrgKind.GROUP]