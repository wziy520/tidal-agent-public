"""E1-T2: hierarchical quota gate on submit/scheduling paths."""

from __future__ import annotations

from datetime import datetime

import pytest

from services.policy.quota_gate import (
    OrgQuotaGate,
    request_for_submission,
)
from tests.conftest import FIXED_NOW, make_tenant
from tidal.adapters.memory_org import MemoryOrgDirectory
from tidal.errors import QuotaExceeded
from tidal.models import Tenant
from tidal.org import OrgKind, OrgUnit
from tidal.quota_tree import OrgQuota, Usage


def _units() -> list[OrgUnit]:
    return [
        OrgUnit(id="grp", kind=OrgKind.GROUP, name="Group", path="grp"),
        OrgUnit(
            id="bu",
            parent_id="grp",
            kind=OrgKind.BU,
            name="Auto",
            path="grp/bu",
        ),
        OrgUnit(
            id="dept",
            parent_id="bu",
            kind=OrgKind.DEPT,
            name="Battery",
            path="grp/bu/dept",
        ),
    ]


class Audit:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def append(self, **fields) -> None:
        self.events.append(fields)


async def _directory(*quotas: OrgQuota) -> MemoryOrgDirectory:
    directory = MemoryOrgDirectory()
    for unit in _units():
        await directory.save(unit)
    for quota in quotas:
        await directory.save_quota(quota)
    return directory


def _tenant(org_unit_id: str | None = "dept") -> Tenant:
    return make_tenant(id="t1", org_unit_id=org_unit_id, created_at=FIXED_NOW)


async def test_leaf_quota_denies_and_names_the_limiting_ancestor() -> None:
    directory = await _directory(
        OrgQuota(org_unit_id="grp", max_concurrent=10),
        OrgQuota(org_unit_id="dept", parent_id="bu", max_concurrent=2),
    )
    gate = OrgQuotaGate(
        directory, lambda ids, now: _usage(concurrent=2)
    )
    with pytest.raises(QuotaExceeded) as excinfo:
        await gate.check_tenant(
            _tenant(),
            request_for_submission(est_cpu=2, est_duration_s=1800),
            now=FIXED_NOW,
            actor="u-1",
        )
    assert "dept" in excinfo.value.message
    assert "max_concurrent" in excinfo.value.message


async def test_ancestor_quota_is_inherited_when_leaf_has_none() -> None:
    directory = await _directory(
        OrgQuota(org_unit_id="grp", max_concurrent=10),
        OrgQuota(org_unit_id="bu", parent_id="grp", max_concurrent=1),
    )
    gate = OrgQuotaGate(directory, lambda ids, now: _usage(concurrent=1))
    audit = Audit()
    gate.audit = audit
    with pytest.raises(QuotaExceeded) as excinfo:
        await gate.check_tenant(
            _tenant(),
            request_for_submission(est_cpu=1, est_duration_s=60),
            now=FIXED_NOW,
            actor="u-1",
            request_id="req-1",
        )
    assert "bu" in excinfo.value.message
    assert audit.events and audit.events[0]["action"] == "quota.hierarchical_rejected"
    assert audit.events[0]["payload"]["limiting_ancestor"] == "bu"


async def test_usage_aggregates_descendants_for_each_ancestor() -> None:
    directory = await _directory(
        OrgQuota(org_unit_id="grp", max_concurrent=2),
        OrgQuota(org_unit_id="dept", parent_id="bu", max_concurrent=10),
    )
    seen: list[frozenset[str]] = []

    async def usage(ids: frozenset[str], _now: datetime) -> Usage:
        seen.append(ids)
        # Descendant usage rolls up into the group.
        return Usage(concurrent=2 if "dept" in ids else 0)

    gate = OrgQuotaGate(directory, usage)
    with pytest.raises(QuotaExceeded):
        await gate.check_tenant(
            _tenant(),
            request_for_submission(est_cpu=1, est_duration_s=60),
            now=FIXED_NOW,
            actor="u-1",
        )
    assert frozenset({"grp", "bu", "dept"}) in seen
    assert frozenset({"dept"}) in seen


async def test_unbound_tenant_is_not_governed() -> None:
    directory = await _directory(OrgQuota(org_unit_id="grp", max_concurrent=0))
    gate = OrgQuotaGate(directory, lambda ids, now: _usage(concurrent=0))
    assert (
        await gate.check_tenant(
            _tenant(None),
            request_for_submission(est_cpu=1, est_duration_s=60),
            now=FIXED_NOW,
            actor="u-1",
        )
        is None
    )


async def test_exclusions_cover_tenants_at_the_hierarchy_cap() -> None:
    directory = await _directory(
        OrgQuota(org_unit_id="bu", parent_id="grp", max_concurrent=1)
    )
    gate = OrgQuotaGate(directory, lambda ids, now: _usage(concurrent=1))
    tenants = [_tenant("dept"), _tenant("unknown")]
    tenants[0] = tenants[0].model_copy(update={"id": "t1"})
    tenants[1] = tenants[1].model_copy(update={"id": "t2", "org_unit_id": "unknown"})
    assert await gate.exclusions(tenants, now=FIXED_NOW) == frozenset({"t1"})


async def _usage(**kwargs) -> Usage:
    return Usage(**kwargs)


def test_policy_mode_defaults_to_enforce(monkeypatch) -> None:
    from tidal.config import TidalSettings

    monkeypatch.delenv("TIDAL_POLICY_MODE", raising=False)
    assert TidalSettings().policy_mode == "enforce"