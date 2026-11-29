"""Org/grant/clearance APIs, tenant org binding and policy explain endpoints."""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.jwt import issue_token
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    FixedClock,
    headers_for,
    make_settings,
    seed_tenant,
)
from tests.unit.policy.conftest import make_request
from tidal.authz import Operations
from tidal.org import Membership


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def _setup():
    settings = make_settings(policy_mode="enforce")
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "tenant-1", "u-1")
    app = create_app(settings, bundle)
    # P1-3: no membership row now means "suspended"; seed the fixture user so
    # the subject is active while still holding no clearance.
    await app.state.org_directory.save_membership(
        Membership(
            uid="u-1",
            org_unit_id="dept-1",
            valid_from=clock.now() - timedelta(days=1),
        )
    )
    return settings, clock, bundle, app


def _unit(unit_id: str, parent_id: str | None, kind: str, path: str) -> dict:
    return {
        "id": unit_id,
        "parent_id": parent_id,
        "kind": kind,
        "name": unit_id,
        "path": path,
    }


@pytest.mark.asyncio
async def test_org_unit_create__rbac_and_tree_validation():
    settings, clock, _, app = await _setup()
    group = _unit("group", None, "group", "group")
    bu = _unit("bu-auto", "group", "bu", "group/bu-auto")
    dept = _unit("dept-a", "bu-auto", "dept", "group/bu-auto/dept-a")
    async with _client(app) as http:
        employee = await http.post(
            "/api/v1/org/units",
            json=group,
            headers=headers_for(settings, clock, "u-1", "tenant-1"),
        )
        assert employee.status_code == 403
        admin = headers_for(
            settings, clock, "admin", "tenant-1", role="platform-admin"
        )
        assert (await http.post("/api/v1/org/units", json=group, headers=admin)).status_code == 201
        assert (await http.post("/api/v1/org/units", json=bu, headers=admin)).status_code == 201
        assert (await http.post("/api/v1/org/units", json=dept, headers=admin)).status_code == 201
        duplicate = await http.post("/api/v1/org/units", json=group, headers=admin)
        assert duplicate.status_code == 200
        bad = _unit("sec-x", "bu-auto", "section", "group/bu-auto/sec-x")
        rejected = await http.post("/api/v1/org/units", json=bad, headers=admin)
        assert rejected.status_code == 400
        listing = await http.get(
            "/api/v1/org/units",
            headers=headers_for(settings, clock, "u-1", "tenant-1"),
        )
        assert listing.json()["meta"]["total"] == 3


@pytest.mark.asyncio
async def test_membership_and_attributes__self_only_attributes():
    settings, clock, _, app = await _setup()
    admin = headers_for(settings, clock, "admin", "tenant-1", role="platform-admin")
    member = headers_for(settings, clock, "u-1", "tenant-1")
    async with _client(app) as http:
        await http.post(
            "/api/v1/org/units",
            json=_unit("group", None, "group", "group"),
            headers=admin,
        )
        await http.post(
            "/api/v1/org/units",
            json=_unit("bu-auto", "group", "bu", "group/bu-auto"),
            headers=admin,
        )
        body = {"org_unit_id": "bu-auto", "title": "engineer"}
        created = await http.put(
            "/api/v1/org/members/u-1", json=body, headers=admin
        )
        assert created.status_code == 200
        assert created.json()["data"]["org_unit_id"] == "bu-auto"
        own = await http.get("/api/v1/org/members/u-1", headers=member)
        assert own.status_code == 200
        other = await http.get(
            "/api/v1/org/members/other",
            headers=member,
        )
        assert other.status_code == 403
        attributes = await http.get(
            "/api/v1/org/members/u-1/attributes", headers=member
        )
        assert attributes.status_code == 200
        data = attributes.json()["data"]
        assert data["bu"] == "bu-auto"
        assert "nationality" not in data
        assert "residency" not in data
        denied = await http.get(
            "/api/v1/org/members/admin/attributes", headers=member
        )
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_grants_and_clearances__rbac_and_self_read():
    settings, clock, _, app = await _setup()
    admin = headers_for(settings, clock, "admin", "tenant-1", role="platform-admin")
    member = headers_for(settings, clock, "u-1", "tenant-1")
    expires = (FIXED_NOW + timedelta(days=30)).isoformat()
    grant = {
        "uid": "u-1",
        "role": "contributor",
        "data_levels": ["L2"],
        "sponsor": "sponsor",
        "expires_at": expires,
    }
    clearance = {
        "uid": "u-1",
        "level": "L2",
        "scope": "default",
        "basis": "onboarding",
        "reviewed_at": FIXED_NOW.isoformat(),
        "expires_at": expires,
    }
    async with _client(app) as http:
        assert (
            await http.post(
                "/api/v1/projects/p-battery/grants", json=grant, headers=member
            )
        ).status_code == 403
        created = await http.post(
            "/api/v1/projects/p-battery/grants", json=grant, headers=admin
        )
        assert created.status_code == 201
        listed = await http.get(
            "/api/v1/projects/p-battery/grants", headers=member
        )
        assert listed.json()["meta"]["total"] == 1
        assert (
            await http.get(
                "/api/v1/projects/p-battery/grants?uid=other", headers=member
            )
        ).status_code == 403
        assert (
            await http.post("/api/v1/clearances", json=clearance, headers=member)
        ).status_code == 403
        created_clearance = await http.post(
            "/api/v1/clearances", json=clearance, headers=admin
        )
        assert created_clearance.status_code == 201
        own = await http.get("/api/v1/clearances", headers=member)
        assert own.json()["meta"]["total"] == 1
        assert (
            await http.get("/api/v1/clearances?uid=other", headers=member)
        ).status_code == 403


@pytest.mark.asyncio
async def test_tenant_org_binding_is_additive():
    settings, clock, bundle, app = await _setup()
    admin = headers_for(settings, clock, "admin", "tenant-1", role="platform-admin")
    async with _client(app) as http:
        response = await http.put(
            "/api/v1/tenants/tenant-1/org",
            json={
                "org_unit_id": "bu-auto",
                "bu": "bu-auto",
                "data_domain": "battery-rd",
                "sovereignty_profile": "airgap_b",
            },
            headers=admin,
        )
    assert response.status_code == 200
    assert response.json()["data"]["bu"] == "bu-auto"
    tenant = await bundle.tenants.get("tenant-1")
    assert tenant is not None
    assert tenant.data_domain == "battery-rd"


@pytest.mark.asyncio
async def test_policy_explain__uses_principal_subject_and_internal_requires_service():
    settings, clock, _, app = await _setup()
    member = headers_for(settings, clock, "u-1", "tenant-1")
    explain_body = {
        "resource": {"kind": "task", "data_level": "L4"},
        "action": {"operation": "task.submit", "task_type": "code_dev"},
    }
    async with _client(app) as http:
        explained = await http.post(
            "/api/v1/policy/explain", json=explain_body, headers=member
        )
        assert explained.status_code == 200
        data = explained.json()["data"]
        assert data["allowed"] is False
        assert data["missing_attributes"] == ["clearance"]
        assert "nationality" not in explained.text
        decision_body = make_request(
            Operations.TASK_SUBMIT
        ).model_dump(mode="json")
        denied = await http.post(
            "/internal/v1/policy/decide", json=decision_body, headers=member
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"
        service_token, _ = issue_token(
            settings,
            uid="svc-policy",
            tenant_id="platform",
            role="platform-admin",
            now=clock.now(),
            service="policy",
        )
        allowed = await http.post(
            "/internal/v1/policy/decide",
            json=decision_body,
            headers={"Authorization": f"Bearer {service_token}"},
        )
        assert allowed.status_code == 200
        assert allowed.json()["data"]["allowed"] is True