"""E2E: hierarchical quota inheritance through the org API and directory."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, headers_for, make_settings
from tidal.quota_tree import OrgQuota, QuotaRequest, QuotaTree, Usage


async def test_ancestor_quota_is_inherited_and_explained() -> None:
    clock = FixedClock()
    settings = make_settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    headers = headers_for(settings, clock, "root", "tenant-1", role="platform-admin")

    units = (
        {"id": "grp", "kind": "group", "name": "Group", "path": "grp"},
        {
            "id": "bu-auto",
            "parent_id": "grp",
            "kind": "bu",
            "name": "Auto",
            "path": "grp/bu-auto",
        },
        {
            "id": "dept-battery",
            "parent_id": "bu-auto",
            "kind": "dept",
            "name": "Battery",
            "path": "grp/bu-auto/dept-battery",
        },
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as api:
        for unit in units:
            created = await api.post("/api/v1/org/units", json=unit, headers=headers)
            assert created.status_code == 201, created.text
        listed = await api.get("/api/v1/org/units", headers=headers)
        assert listed.status_code == 200
        assert listed.json()["meta"]["total"] == 3

    directory = app.state.org_directory
    org_units = await directory.list_units()
    quotas = [
        OrgQuota(
            org_unit_id="grp",
            max_concurrent=10,
            daily_cpu_hours=100.0,
            daily_tokens=1_000_000,
        ),
        OrgQuota(
            org_unit_id="bu-auto",
            parent_id="grp",
            max_concurrent=5,
            daily_cpu_hours=50.0,
        ),
    ]
    tree = QuotaTree(org_units, quotas)

    effective = tree.effective("dept-battery")
    assert effective.max_concurrent == 5  # inherited from the BU
    assert effective.daily_cpu_hours == 50.0
    assert effective.daily_tokens == 1_000_000  # only the group sets it
    assert effective.path == ("grp", "bu-auto", "dept-battery")

    within = tree.check(
        "dept-battery",
        Usage(concurrent=2, cpu_hours=5.0, tokens=100),
        QuotaRequest(concurrent=2, cpu_hours=10.0, tokens=100),
    )
    assert within.allowed is True
    assert within.limiting_ancestor == "bu-auto"

    denied = tree.check(
        "dept-battery",
        Usage(concurrent=4, cpu_hours=10.0, tokens=100),
        QuotaRequest(concurrent=2),
    )
    assert denied.allowed is False
    assert denied.limiting_ancestor == "bu-auto"
    assert denied.reason == "quota_exceeded"
    assert any("bu-auto:max_concurrent" in reason for reason in denied.reason_chain)

    # Leaf quota narrows further; the leaf becomes the limiting ancestor.
    quotas.append(
        OrgQuota(
            org_unit_id="dept-battery",
            parent_id="bu-auto",
            max_concurrent=3,
            daily_cpu_hours=20.0,
        )
    )
    narrowed = QuotaTree(org_units, quotas)
    assert narrowed.effective("dept-battery").max_concurrent == 3
    leaf_denied = narrowed.check(
        "dept-battery", Usage(concurrent=2), QuotaRequest(concurrent=2)
    )
    assert leaf_denied.allowed is False
    assert leaf_denied.limiting_ancestor == "dept-battery"