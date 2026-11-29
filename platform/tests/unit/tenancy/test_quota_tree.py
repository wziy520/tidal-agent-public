"""Hierarchical quota tree: ancestor minima, parent caps, borrowing, reasons."""

from __future__ import annotations

import pytest

from tidal.errors import NotFound, ValidationError
from tidal.quota_tree import (
    OrgQuota,
    QuotaTree,
    Usage,
    quota_daily_limit,
)


def _tree(units, quotas) -> QuotaTree:
    return QuotaTree(units, quotas)


def test_effective__ancestor_min_and_path(org_units):
    group, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [
            OrgQuota(org_unit_id=group.id, daily_cpu_hours=1000, max_concurrent=50),
            OrgQuota(
                org_unit_id=bu.id, parent_id=group.id, daily_cpu_hours=500, weight=2.0
            ),
            OrgQuota(org_unit_id=dept.id, daily_cpu_hours=100),
        ],
    )
    effective = tree.effective(dept.id)
    assert effective.daily_cpu_hours == 100
    assert effective.max_concurrent == 50
    assert effective.limiting_ancestor == dept.id
    assert effective.weight == 1.0
    assert effective.path == (group.id, bu.id, "div-power", dept.id)


def test_effective__no_quota_is_unbounded(org_units):
    section = org_units[4]
    tree = _tree(org_units, [])
    effective = tree.effective(section.id)
    assert effective.daily_cpu_hours is None
    assert effective.max_concurrent is None
    assert effective.limiting_ancestor is None
    assert effective.path[-1] == section.id


def test_check__allowed_with_remaining(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100, max_concurrent=10)],
    )
    decision = tree.check(
        dept.id, Usage(), requested=_request(cpu_hours=9.0, concurrent=1)
    )
    assert decision.allowed
    assert decision.reason == "allowed"
    assert decision.remaining.cpu_hours == pytest.approx(100.0)
    assert decision.limiting_ancestor == bu.id


def test_check__child_exceeding_parent_is_denied(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [
            OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100),
            OrgQuota(org_unit_id=dept.id, daily_cpu_hours=1000),
        ],
    )
    decision = tree.check(dept.id, Usage(), _request(cpu_hours=150.0))
    assert not decision.allowed
    assert decision.limiting_ancestor == bu.id
    assert decision.reason == "quota_exceeded"
    assert any("bu-auto:daily_cpu_hours 0+150>100" in item for item in decision.reason_chain)


def test_check__ancestor_aggregate_usage_blocks_leaf(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units, [OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100)]
    )
    usage = {bu.id: Usage(cpu_hours=90.0), dept.id: Usage(cpu_hours=5.0)}
    decision = tree.check(dept.id, usage, _request(cpu_hours=20.0))
    assert not decision.allowed
    assert decision.limiting_ancestor == bu.id
    assert any("bu-auto:daily_cpu_hours 90+20>100" in item for item in decision.reason_chain)


def test_check__borrow_allowed_when_window_open_and_parent_headroom(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [
            OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100),
            OrgQuota(
                org_unit_id=dept.id,
                daily_cpu_hours=10,
                borrow_limit=5,
            ),
        ],
    )
    usage = {dept.id: Usage(cpu_hours=10.0), bu.id: Usage(cpu_hours=1.0)}
    decision = tree.check(
        dept.id,
        usage,
        _request(cpu_hours=3.0, borrow=True),
        window_open=True,
    )
    assert decision.allowed
    assert decision.borrowed


def test_check__borrow_blocked_when_window_closed(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [
            OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100),
            OrgQuota(
                org_unit_id=dept.id,
                daily_cpu_hours=10,
                borrow_limit=5,
            ),
        ],
    )
    usage = {dept.id: Usage(cpu_hours=10.0), bu.id: Usage(cpu_hours=1.0)}
    decision = tree.check(
        dept.id, usage, _request(cpu_hours=3.0, borrow=True), window_open=False
    )
    assert not decision.allowed
    assert not decision.borrowed


def test_check__borrow_limit_and_parent_headroom(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(
        org_units,
        [
            OrgQuota(org_unit_id=bu.id, daily_cpu_hours=100),
            OrgQuota(
                org_unit_id=dept.id,
                daily_cpu_hours=10,
                borrow_limit=5,
            ),
        ],
    )
    usage = {dept.id: Usage(cpu_hours=10.0), bu.id: Usage(cpu_hours=1.0)}
    too_much = tree.check(
        dept.id, usage, _request(cpu_hours=6.0, borrow=True), window_open=True
    )
    assert not too_much.allowed
    no_headroom_usage = {dept.id: Usage(cpu_hours=10.0), bu.id: Usage(cpu_hours=100.0)}
    no_headroom = tree.check(
        dept.id,
        no_headroom_usage,
        _request(cpu_hours=3.0, borrow=True),
        window_open=True,
    )
    assert not no_headroom.allowed


def test_check__concurrency_limit(org_units):
    _, bu, _, dept, _ = org_units
    tree = _tree(org_units, [OrgQuota(org_unit_id=bu.id, max_concurrent=2)])
    usage = {bu.id: Usage(concurrent=2)}
    decision = tree.check(dept.id, usage, _request(concurrent=1))
    assert not decision.allowed
    assert any("max_concurrent 2+1>2" in item for item in decision.reason_chain)


def test_quota_tree__validation_errors(org_units):
    with pytest.raises(ValidationError, match="duplicate org unit"):
        _tree((org_units[0], org_units[0]), [])
    with pytest.raises(ValidationError, match="unknown org unit"):
        _tree(org_units, [OrgQuota(org_unit_id="missing")])
    with pytest.raises(ValidationError, match="duplicate quota"):
        _tree(
            org_units,
            [
                OrgQuota(org_unit_id=org_units[1].id),
                OrgQuota(org_unit_id=org_units[1].id),
            ],
        )
    with pytest.raises(ValidationError, match="disagrees"):
        _tree(
            org_units,
            [
                OrgQuota(
                    org_unit_id=org_units[1].id,
                    parent_id="other",
                )
            ],
        )


def test_quota_tree__unknown_unit_and_immutability(org_units):
    tree = _tree(org_units, [])
    with pytest.raises(NotFound):
        tree.ancestor_chain("missing")
    with pytest.raises(TypeError):
        tree.quotas["x"] = OrgQuota(org_unit_id="x")  # type: ignore[index]


def test_quota_daily_limit__unknown_metric():
    quota = OrgQuota(org_unit_id="x", daily_cpu_hours=1)
    assert quota_daily_limit(quota, "cpu") == 1
    assert quota_daily_limit(quota, "tokens") is None
    with pytest.raises(ValueError):
        quota_daily_limit(quota, "gpu")


def _request(**overrides):
    from tidal.quota_tree import QuotaRequest

    data = {"concurrent": 1, "cpu_hours": 0.0, "tokens": 0, "borrow": False}
    data.update(overrides)
    return QuotaRequest(**data)