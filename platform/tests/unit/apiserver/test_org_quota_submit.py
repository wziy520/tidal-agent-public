"""E1-T2: submission really enforces hierarchical quota inheritance."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.conftest import make_tenant
from tests.unit.apiserver.conftest import FixedClock, code_dev_payload, headers_for, make_settings
from tidal.org import OrgKind, OrgUnit
from tidal.quota_tree import OrgQuota


async def _seed(app, clock: FixedClock, *, quotas: list[OrgQuota]):
    directory = app.state.org_directory
    units = [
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
    for unit in units:
        await directory.save(unit)
    for quota in quotas:
        await directory.save_quota(quota)
    tenant = make_tenant(
        id="tenant-1",
        owner_uid="u-1",
        org_unit_id="dept",
        created_at=clock.now(),
    )
    await app.state.repos.tenants.save(tenant)
    await app.state.repos.tenant_meta.set_status("tenant-1", "active")


async def _client(app):
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_leaf_quota_rejects_second_submission_without_creating_a_task() -> None:
    clock = FixedClock()
    settings = make_settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    await _seed(
        app,
        clock,
        quotas=[
            OrgQuota(org_unit_id="grp", max_concurrent=10),
            OrgQuota(org_unit_id="dept", parent_id="bu", max_concurrent=1),
        ],
    )
    headers = headers_for(settings, clock, "u-1", "tenant-1")
    async with await _client(app) as api:
        first = await api.post("/api/v1/tasks", json=code_dev_payload(), headers=headers)
        assert first.status_code == 201, first.text
        second = await api.post("/api/v1/tasks", json=code_dev_payload(), headers=headers)
        assert second.status_code == 429, second.text
        assert second.json()["error"]["code"] == "QUOTA_EXCEEDED"
        assert "dept" in second.json()["error"]["message"]
    tasks, total = await app.state.repos.tasks.list(None, None, 1, 10)
    assert total == 1
    assert tasks[0].org_unit_id == "dept"


async def test_quota_api_is_platform_admin_only_and_round_trips() -> None:
    clock = FixedClock()
    settings = make_settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    await _seed(app, clock, quotas=[])
    employee = headers_for(settings, clock, "u-1", "tenant-1")
    admin = headers_for(settings, clock, "root", "tenant-1", role="platform-admin")
    payload = {"max_concurrent": 3, "daily_cpu_hours": 10.0}
    async with await _client(app) as api:
        forbidden = await api.put(
            "/api/v1/org/units/dept/quota", json=payload, headers=employee
        )
        assert forbidden.status_code == 403
        saved = await api.put(
            "/api/v1/org/units/dept/quota", json=payload, headers=admin
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["max_concurrent"] == 3
        fetched = await api.get("/api/v1/org/units/dept/quota", headers=employee)
        assert fetched.status_code == 200
        assert fetched.json()["data"]["daily_cpu_hours"] == 10.0


async def test_parent_quota_is_inherited_by_a_leaf_without_quota() -> None:
    clock = FixedClock()
    settings = make_settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    await _seed(
        app,
        clock,
        quotas=[OrgQuota(org_unit_id="bu", parent_id="grp", max_concurrent=1)],
    )
    headers = headers_for(settings, clock, "u-1", "tenant-1")
    async with await _client(app) as api:
        first = await api.post("/api/v1/tasks", json=code_dev_payload(), headers=headers)
        assert first.status_code == 201, first.text
        second = await api.post("/api/v1/tasks", json=code_dev_payload(), headers=headers)
        assert second.status_code == 429, second.text
        assert "bu" in second.json()["error"]["message"]