"""T-07: automatic tenant provisioning on first login."""

from __future__ import annotations

import asyncio

from tests.unit.apiserver.conftest import seed_tenant


async def _dev_token(client, uid: str, tenant_id: str | None = None, role: str = "employee"):
    payload = {"uid": uid, "role": role}
    if tenant_id is not None:
        payload["tenant_id"] = tenant_id
    return await client.post("/api/v1/auth/dev-token", json=payload)


async def test_first_login_provisions_employee_tenant(client, bundle, auth):
    response = await _dev_token(client, "newbie")
    assert response.status_code == 200
    token = response.json()["data"]["token"]
    me = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    data = me.json()["data"]
    owned = await bundle.tenants.by_owner("newbie")
    assert len(owned) == 1
    tenant = owned[0]
    assert data["tenant_id"] == tenant.id
    assert tenant.namespace == "tidal-u-newbie"
    assert tenant.quota.daily_cpu_hours == 200.0
    assert await bundle.tenant_meta.get_status(tenant.id) == "provisioning"


async def test_second_login_reuses_tenant(client, bundle, auth):
    first = await _dev_token(client, "repeat")
    second = await _dev_token(client, "repeat")
    first_tenant = (
        await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {first.json()['data']['token']}"},
        )
    ).json()["data"]["tenant_id"]
    second_tenant = (
        await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {second.json()['data']['token']}"},
        )
    ).json()["data"]["tenant_id"]
    assert first_tenant == second_tenant
    assert len(await bundle.tenants.by_owner("repeat")) == 1


async def test_concurrent_first_login_provisions_once(client, bundle):
    responses = await asyncio.gather(
        *[_dev_token(client, "racer") for _ in range(5)]
    )
    assert all(response.status_code == 200 for response in responses)
    owned = await bundle.tenants.by_owner("racer")
    assert len(owned) == 1
    events = await bundle.outbox.entries()
    provisioning = [event for event in events if event.topic == "tenant.provision_requested"]
    assert len(provisioning) == 1
    assert provisioning[0].payload["namespace"] == "tidal-u-racer"
    entries, total = await bundle.audits.query(None, 1, 100)
    actions = [entry.action for entry in entries]
    assert actions.count("tenant.provisioned") == 1
    assert total >= 1


async def test_explicit_existing_tenant_hint(client, bundle, auth):
    await seed_tenant(bundle, "t1", "owner1")
    response = await _dev_token(client, "owner1", tenant_id="t1")
    assert response.status_code == 200
    token = response.json()["data"]["token"]
    me = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me.json()["data"]["tenant_id"] == "t1"


async def test_foreign_tenant_hint_forbidden(client, bundle, auth):
    await seed_tenant(bundle, "t1", "owner1")
    response = await _dev_token(client, "intruder", tenant_id="t1")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_unknown_tenant_hint_not_found(client, bundle):
    response = await _dev_token(client, "someone", tenant_id="missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_platform_admin_may_use_foreign_tenant(client, bundle, auth):
    await seed_tenant(bundle, "t1", "owner1")
    response = await _dev_token(client, "root", tenant_id="t1", role="platform-admin")
    assert response.status_code == 200
    token = response.json()["data"]["token"]
    me = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me.json()["data"]["tenant_id"] == "t1"
    assert me.json()["data"]["role"] == "platform-admin"

async def test_failed_login_is_audited(client, bundle):
    await seed_tenant(bundle, "t1", "owner1")
    response = await _dev_token(client, "intruder", tenant_id="t1")
    assert response.status_code == 403
    entries, _ = await bundle.audits.query(None, 1, 20)
    assert "auth.login_failed" in [entry.action for entry in entries]
