"""T-16: tenant management API and quota/status updates."""

from __future__ import annotations

from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_tenant,
)


async def test_platform_admin_creates_employee_tenant(client, bundle, auth):
    headers = auth("root", "tadmin", role="platform-admin")
    response = await client.post(
        "/api/v1/tenants",
        json={
            "owner_uid": "newowner",
            "display_name": "New Owner",
            "kind": "employee",
            "quota": {"max_concurrent": 30, "daily_cpu_hours": 100.0},
        },
        headers=headers,
    )
    assert response.status_code == 201
    tenant = response.json()["data"]
    assert tenant["namespace"] == "tidal-u-newowner"
    assert tenant["status"] == "provisioning"
    assert tenant["quota"]["max_concurrent"] == 30
    events = await bundle.outbox.entries()
    assert events[0].topic == "tenant.provision_requested"
    assert events[0].payload["namespace"] == "tidal-u-newowner"


async def test_create_team_tenant_namespace(client, bundle, auth):
    headers = auth("root", "tadmin", role="platform-admin")
    response = await client.post(
        "/api/v1/tenants",
        json={"owner_uid": "teamowner", "display_name": "Team", "kind": "team"},
        headers=headers,
    )
    tenant = response.json()["data"]
    assert tenant["namespace"].startswith("tidal-t-teamowner-")
    assert len(tenant["namespace"].rsplit("-", 1)[1]) == 8


async def test_duplicate_employee_owner_conflict(client, bundle, auth):
    await seed_tenant(bundle, "t1", "dupowner")
    response = await client.post(
        "/api/v1/tenants",
        json={"owner_uid": "dupowner", "display_name": "dup"},
        headers=auth("root", "tadmin", role="platform-admin"),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"


async def test_namespace_cannot_be_supplied(client, bundle, auth):
    response = await client.post(
        "/api/v1/tenants",
        json={"owner_uid": "x", "display_name": "x", "namespace": "tidal-u-hack"},
        headers=auth("root", "tadmin", role="platform-admin"),
    )
    assert response.status_code == 400


async def test_quota_bounds_enforced(client, bundle, auth):
    response = await client.post(
        "/api/v1/tenants",
        json={
            "owner_uid": "x",
            "display_name": "x",
            "quota": {"max_concurrent": 0},
        },
        headers=auth("root", "tadmin", role="platform-admin"),
    )
    assert response.status_code == 400


async def test_tenant_admin_sees_only_own_tenant(client, bundle, auth):
    await seed_tenant(bundle, "t1", "admin1")
    await seed_tenant(bundle, "t2", "someone")
    headers = auth("admin1", "t1", role="tenant-admin")
    listing = await client.get("/api/v1/tenants", headers=headers)
    assert listing.json()["meta"]["total"] == 1
    assert listing.json()["data"][0]["id"] == "t1"
    foreign = await client.get("/api/v1/tenants/t2", headers=headers)
    assert foreign.status_code == 404


async def test_employee_lists_owned_tenants(client, bundle, auth):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "other")
    listing = await client.get("/api/v1/tenants", headers=auth("emp1", "t1"))
    assert [row["id"] for row in listing.json()["data"]] == ["t1"]


async def test_update_tenant_writes_audit(client, bundle, auth):
    await seed_tenant(bundle, "t2", "owner2")
    response = await client.put(
        "/api/v1/tenants/t2",
        json={
            "display_name": "Renamed",
            "status": "suspended",
            "quota": {"max_concurrent": 50},
        },
        headers=auth("root", "tadmin", role="platform-admin"),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["display_name"] == "Renamed"
    assert data["status"] == "suspended"
    assert data["quota"]["max_concurrent"] == 50
    entries, _ = await bundle.audits.query(None, 1, 50)
    updated = [entry for entry in entries if entry.action == "tenant.updated"]
    assert updated[0].payload["changed_fields"] == [
        "display_name",
        "quota",
        "status",
    ]


async def test_update_unknown_tenant(client, bundle, auth):
    response = await client.put(
        "/api/v1/tenants/missing",
        json={"display_name": "x"},
        headers=auth("root", "tadmin", role="platform-admin"),
    )
    assert response.status_code == 404


async def test_suspended_tenant_cannot_submit(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1", status="suspended")
    response = await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u1", "t1")
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"