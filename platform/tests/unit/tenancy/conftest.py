"""Shared fixtures for E1 tenancy tests."""

from __future__ import annotations

from datetime import datetime

import pytest

from tests.conftest import FIXED_NOW
from tidal.org import DataLevel, OrgKind, OrgUnit, PrincipalAttributes


def make_unit(
    unit_id: str,
    *,
    parent: OrgUnit | None = None,
    kind: OrgKind = OrgKind.DEPT,
    path: str | None = None,
    **overrides,
) -> OrgUnit:
    resolved_path = path or (
        f"{parent.path}/{unit_id}" if parent is not None else unit_id
    )
    data = {
        "id": unit_id,
        "parent_id": parent.id if parent is not None else None,
        "kind": kind,
        "name": unit_id,
        "path": resolved_path,
        **overrides,
    }
    return OrgUnit(**data)


@pytest.fixture
def now() -> datetime:
    return FIXED_NOW


@pytest.fixture
def org_units() -> tuple[OrgUnit, ...]:
    group = make_unit("group", kind=OrgKind.GROUP)
    bu = make_unit("bu-auto", parent=group, kind=OrgKind.BU)
    division = make_unit("div-power", parent=bu, kind=OrgKind.DIVISION)
    dept = make_unit("dept-battery", parent=division, kind=OrgKind.DEPT)
    section = make_unit("sec-cell", parent=dept, kind=OrgKind.SECTION)
    return (group, bu, division, dept, section)


@pytest.fixture
def dept_unit(org_units: tuple[OrgUnit, ...]) -> OrgUnit:
    return org_units[3]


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
        employment_type="full_time",
        status="active",
    )