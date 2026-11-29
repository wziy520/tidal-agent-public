"""PEP-1 API integration: deny before task creation, audit, no admin override."""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.policy.bundle import PolicyData
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    FixedClock,
    code_dev_payload,
    headers_for,
    make_settings,
)
from tidal.adapters.memory_org import MemoryOrgDirectory
from tidal.authz import Decision
from tidal.models import Tenant, TenantQuota
from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
)
from tidal.statemachine import TaskState


class DenyClient:
    mode = "enforce"
    data = PolicyData()

    def __init__(self, reason: str = "export_control_denied") -> None:
        self.reason = reason
        self.calls = 0

    async def decide(self, req, *, pep=None):
        self.calls += 1
        return Decision(
            allowed=False,
            policy_id="hard.export_control",
            reason=self.reason,
            hard_deny=True,
        )

    async def explain(self, req):  # pragma: no cover - not used by PEP-1
        raise AssertionError("explain is not called by the submission guard")


async def _seed_tenant(bundle, *, bu: str | None = None) -> Tenant:
    tenant = Tenant(
        id="tenant-1",
        owner_uid="u-1",
        display_name="tenant",
        namespace="tidal-u-u-1",
        quota=TenantQuota(),
        created_at=FIXED_NOW,
        bu=bu,
    )
    await bundle.tenants.save(tenant)
    await bundle.tenant_meta.set_status(tenant.id, "active")
    return tenant


async def _seed_directory() -> MemoryOrgDirectory:
    directory = MemoryOrgDirectory()
    group = OrgUnit(
        id="group",
        parent_id=None,
        kind=OrgKind.GROUP,
        name="group",
        path="group",
    )
    bu = OrgUnit(
        id="bu-auto",
        parent_id="group",
        kind=OrgKind.BU,
        name="bu-auto",
        path="group/bu-auto",
    )
    await directory.save(group)
    await directory.save(bu)
    await directory.save_membership(
        Membership(
            uid="u-1",
            org_unit_id="bu-auto",
            valid_from=FIXED_NOW - timedelta(days=1),
        )
    )
    await directory.save_clearance(
        Clearance(
            uid="u-1",
            level=DataLevel.L2,
            scope="default",
            basis="onboarding",
            reviewed_at=FIXED_NOW - timedelta(days=1),
            expires_at=FIXED_NOW + timedelta(days=30),
        )
    )
    return directory


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


@pytest.mark.asyncio
async def test_hard_deny__403_and_no_task_created():
    settings = make_settings(policy_mode="enforce")
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    await _seed_tenant(bundle)
    deny = DenyClient()
    app = create_app(settings, bundle, policy_client=deny)
    async with _client(app) as http:
        response = await http.post(
            "/api/v1/tasks",
            json=code_dev_payload(),
            headers=headers_for(settings, clock, "u-1", "tenant-1"),
        )
    assert response.status_code == 403
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "export_control_denied"
    assert body["error"]["details"][0]["hard_deny"] is True
    assert deny.calls == 1
    _, total = await bundle.tasks.list(None, None, 1, 10)
    assert total == 0
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert any(entry.action == "policy.denied" for entry in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["employee", "tenant-admin", "platform-admin"])
async def test_hard_deny__cannot_be_overridden_by_role(role):
    settings = make_settings(policy_mode="enforce")
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    await _seed_tenant(bundle)
    app = create_app(settings, bundle, policy_client=DenyClient())
    async with _client(app) as http:
        response = await http.post(
            "/api/v1/tasks",
            json=code_dev_payload(),
            headers=headers_for(settings, clock, "u-1", "tenant-1", role=role),
        )
    assert response.status_code == 403
    _, total = await bundle.tasks.list(None, None, 1, 10)
    assert total == 0


@pytest.mark.asyncio
async def test_real_engine_allows_onboarded_user():
    settings = make_settings(policy_mode="enforce")
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    await _seed_tenant(bundle)
    directory = await _seed_directory()
    app = create_app(settings, bundle, org_directory=directory)
    async with _client(app) as http:
        response = await http.post(
            "/api/v1/tasks",
            json=code_dev_payload(),
            headers=headers_for(settings, clock, "u-1", "tenant-1"),
        )
    assert response.status_code == 201
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.state is TaskState.QUEUED


@pytest.mark.asyncio
async def test_real_engine_denies_cross_bu_project():
    settings = make_settings(policy_mode="enforce")
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    await _seed_tenant(bundle, bu="bu-other")
    directory = await _seed_directory()
    app = create_app(settings, bundle, org_directory=directory)
    payload = code_dev_payload()
    payload["params"]["project_id"] = "p-other"
    async with _client(app) as http:
        response = await http.post(
            "/api/v1/tasks",
            json=payload,
            headers=headers_for(settings, clock, "u-1", "tenant-1"),
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "policy_denied"
    assert response.json()["error"]["message"] == "project_not_granted"
    _, total = await bundle.tasks.list(None, None, 1, 10)
    assert total == 0