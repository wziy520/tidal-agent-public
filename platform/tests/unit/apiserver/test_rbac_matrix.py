"""T-06: the RBAC matrix, cell by cell, including anti-enumeration 404s."""

from __future__ import annotations

import pytest

from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_rbac_world,
)


@pytest.fixture
async def world(bundle):
    return await seed_rbac_world(bundle)


async def test_employee_cannot_read_other_tenant_task(client, world, auth):
    response = await client.get(
        f"/api/v1/tasks/{world['task2'].id}", headers=auth("emp1", "t1")
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_employee_task_list_is_owner_scoped(client, world, auth):
    response = await client.get("/api/v1/tasks", headers=auth("emp1", "t1"))
    body = response.json()
    assert body["meta"]["total"] == 1
    assert body["data"][0]["id"] == world["task1"].id


async def test_employee_cannot_cancel_foreign_task(client, world, auth):
    response = await client.post(
        f"/api/v1/tasks/{world['task2'].id}/cancel", headers=auth("emp1", "t1")
    )
    assert response.status_code == 404


async def test_employee_cannot_use_tenant_header(client, world, auth):
    response = await client.get(
        "/api/v1/tasks",
        headers={**auth("emp1", "t1"), "X-Tenant-Id": "t2"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_employee_cannot_create_template_or_tenant(client, world, auth):
    template_payload = {
        "name": "nope",
        "display_name": "nope",
        "task_type": "doc",
        "scope": "team",
        "params_schema": {"type": "object"},
    }
    created = await client.post(
        "/api/v1/templates", json=template_payload, headers=auth("emp1", "t1")
    )
    assert created.status_code == 403
    tenant = await client.post(
        "/api/v1/tenants",
        json={"owner_uid": "x", "display_name": "x"},
        headers=auth("emp1", "t1"),
    )
    assert tenant.status_code == 403


async def test_employee_audit_is_actor_scoped(client, world, auth):
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("emp1", "t1")
    )
    response = await client.get("/api/v1/audit", headers=auth("emp1", "t1"))
    actions = [row["action"] for row in response.json()["data"]]
    actors = {row["actor"] for row in response.json()["data"]}
    assert "task.submitted" in actions
    assert actors == {"emp1"}


async def test_employee_cannot_verify_chain(client, world, auth):
    response = await client.get("/api/v1/audit/verify", headers=auth("emp1", "t1"))
    assert response.status_code == 403


async def test_employee_cannot_read_cross_tenant_usage(client, world, auth):
    response = await client.get(
        "/api/v1/usage/daily?tenant_id=t2", headers=auth("emp1", "t1")
    )
    assert response.status_code == 403


async def test_tenant_admin_scope(client, world, auth):
    headers = auth("admin1", "t1", role="tenant-admin")
    task2 = await client.get(f"/api/v1/tasks/{world['task2'].id}", headers=headers)
    assert task2.status_code == 404
    listing = await client.get("/api/v1/tasks", headers=headers)
    assert listing.json()["meta"]["total"] == 1
    tenants = await client.get("/api/v1/tenants", headers=headers)
    assert tenants.json()["meta"]["total"] == 1
    foreign_tenant = await client.get("/api/v1/tenants/t2", headers=headers)
    assert foreign_tenant.status_code == 404
    usage = await client.get("/api/v1/usage/daily?tenant_id=t2", headers=headers)
    assert usage.status_code == 403
    verify = await client.get("/api/v1/audit/verify", headers=headers)
    assert verify.status_code == 200


async def test_tenant_admin_can_create_team_template(client, bundle, auth):
    payload = {
        "name": "team-tpl",
        "display_name": "Team template",
        "task_type": "doc",
        "scope": "team",
        "params_schema": {"type": "object"},
    }
    response = await client.post(
        "/api/v1/templates",
        json=payload,
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    assert response.status_code == 201
    assert response.json()["data"]["tenant_id"] == "t1"
    assert response.json()["data"]["version"] == 1


async def test_platform_admin_cross_tenant_task(client, world, auth):
    headers = auth("admin1", "tadmin", role="platform-admin")
    without_header = await client.get(
        f"/api/v1/tasks/{world['task2'].id}", headers=headers
    )
    assert without_header.status_code == 404
    with_header = await client.get(
        f"/api/v1/tasks/{world['task2'].id}",
        headers={**headers, "X-Tenant-Id": "t2"},
    )
    assert with_header.status_code == 200
    listed = await client.get(
        "/api/v1/tasks", headers={**headers, "X-Tenant-Id": "t2"}
    )
    assert listed.json()["meta"]["total"] == 1


async def test_platform_admin_submit_to_tenant_header(client, world, auth):
    headers = auth("admin1", "tadmin", role="platform-admin")
    response = await client.post(
        "/api/v1/tasks",
        json=code_dev_payload(),
        headers={**headers, "X-Tenant-Id": "t2"},
    )
    assert response.status_code == 201
    assert response.json()["data"]["tenant_id"] == "t2"


async def test_platform_admin_sees_all_tenants_and_updates(client, world, auth):
    headers = auth("admin1", "tadmin", role="platform-admin")
    tenants = await client.get("/api/v1/tenants", headers=headers)
    assert tenants.json()["meta"]["total"] == 4
    updated = await client.put(
        "/api/v1/tenants/t2",
        json={"display_name": "Tenant Two", "status": "active"},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["display_name"] == "Tenant Two"


async def test_auditor_read_only_but_global(client, world, auth):
    headers = auth("aud", "taud", role="auditor")
    listing = await client.get("/api/v1/tasks", headers=headers)
    assert listing.json()["meta"]["total"] == 2
    detail = await client.get(f"/api/v1/tasks/{world['task2'].id}", headers=headers)
    assert detail.status_code == 200
    submit = await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=headers
    )
    assert submit.status_code == 403
    cancel = await client.post(
        f"/api/v1/tasks/{world['task1'].id}/cancel", headers=headers
    )
    assert cancel.status_code == 403
    template = await client.post(
        "/api/v1/templates",
        json={
            "name": "auditor-template",
            "display_name": "x",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
        },
        headers=headers,
    )
    assert template.status_code == 403
    audit = await client.get("/api/v1/audit", headers=headers)
    assert audit.status_code == 200
    verify = await client.get("/api/v1/audit/verify", headers=headers)
    assert verify.status_code == 200
    tenants = await client.get("/api/v1/tenants", headers=headers)
    assert tenants.json()["meta"]["total"] == 4


async def test_auditor_cannot_use_tenant_header(client, world, auth):
    response = await client.get(
        "/api/v1/tasks",
        headers={**auth("aud", "taud", role="auditor"), "X-Tenant-Id": "t1"},
    )
    assert response.status_code == 403


async def test_tidal_status_allowed_for_every_role(client, world, auth):
    for headers in (
        auth("emp1", "t1"),
        auth("admin1", "t1", role="tenant-admin"),
        auth("admin1", "tadmin", role="platform-admin"),
        auth("aud", "taud", role="auditor"),
    ):
        response = await client.get("/api/v1/tidal/status", headers=headers)
        assert response.status_code == 200

async def test_tenant_header_is_globally_rejected_for_non_admin(client, world, auth):
    response = await client.get(
        "/api/v1/tenants",
        headers={**auth("emp1", "t1"), "X-Tenant-Id": "t2"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
