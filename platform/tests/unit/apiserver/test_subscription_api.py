"""Subscription HTTP API: CRUD, owner isolation and trigger endpoints."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.services.subscription_service import SubscriptionService
from tests.unit.apiserver.conftest import seed_tenant
from tidal.adapters.subscription import MemorySubscriptionStore


class FakeSubmitter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def submit(self, **kwargs: Any):
        self.calls.append(kwargs)
        return SimpleNamespace(task=SimpleNamespace(id=f"task-{len(self.calls)}"))


async def _tenant_lookup(tenant_id: str):
    return object() if tenant_id in {"t1", "t2"} else None


async def _service_principal() -> Principal:
    return Principal(
        uid="svc-scheduler",
        tenant_id="platform",
        role="platform-admin",
        service="scheduler",
        auth_kind="service",
    )


def _build_app(settings, bundle, clock):
    fake = FakeSubmitter()
    service = SubscriptionService(
        MemorySubscriptionStore(),
        submit=fake.submit,
        clock=clock.now,
        tenant_lookup=_tenant_lookup,
    )
    app = create_app(settings, bundle, subscription_service=service)
    return app, service, fake


async def _client_for(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "workflow_id": "US-210",
        "params": {"rules": ["dead_link"]},
    }
    payload.update(overrides)
    return payload


async def test_create_list_get_patch_delete(client, bundle, auth) -> None:
    await seed_tenant(bundle, "t1", "u1")
    created = await client.post(
        "/api/v1/subscriptions",
        json=_payload(cron="0 22 * * 0", timezone="Asia/Shanghai"),
        headers=auth("u1", "t1"),
    )
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["workflow_id"] == "US-210"
    assert data["owner_uid"] == "u1"
    assert data["tenant_id"] == "t1"
    assert data["cron"] == "0 22 * * 0"
    assert data["task_type"] == "review"
    assert data["params"] == {"rules": ["dead_link"]}
    assert data["next_run_at"]

    listed = await client.get("/api/v1/subscriptions", headers=auth("u1", "t1"))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["data"]] == [data["id"]]

    fetched = await client.get(
        f"/api/v1/subscriptions/{data['id']}", headers=auth("u1", "t1")
    )
    assert fetched.status_code == 200

    patched = await client.patch(
        f"/api/v1/subscriptions/{data['id']}",
        json={"cron": "0 23 * * 0", "enabled": False, "task_type": "doc"},
        headers=auth("u1", "t1"),
    )
    assert patched.status_code == 200
    updated = patched.json()["data"]
    assert updated["enabled"] is False and updated["next_run_at"] is None
    assert updated["task_type"] == "doc"

    deleted = await client.delete(
        f"/api/v1/subscriptions/{data['id']}", headers=auth("u1", "t1")
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    missing = await client.get(
        f"/api/v1/subscriptions/{data['id']}", headers=auth("u1", "t1")
    )
    assert missing.status_code == 404


async def test_owner_isolation_over_http(client, bundle, auth) -> None:
    await seed_tenant(bundle, "t1", "u1")
    created = await client.post(
        "/api/v1/subscriptions", json=_payload(), headers=auth("u1", "t1")
    )
    sub_id = created.json()["data"]["id"]
    other_headers = auth("u2", "t1")
    assert (await client.get("/api/v1/subscriptions", headers=other_headers)).json()[
        "data"
    ] == []
    for response in (
        await client.get(f"/api/v1/subscriptions/{sub_id}", headers=other_headers),
        await client.patch(
            f"/api/v1/subscriptions/{sub_id}",
            json={"enabled": False},
            headers=other_headers,
        ),
        await client.delete(
            f"/api/v1/subscriptions/{sub_id}", headers=other_headers
        ),
    ):
        assert response.status_code == 404
    still_there = await client.get(
        f"/api/v1/subscriptions/{sub_id}", headers=auth("u1", "t1")
    )
    assert still_there.status_code == 200


async def test_presets_endpoint_lists_fourteen_stories(client, auth) -> None:
    response = await client.get(
        "/api/v1/subscriptions/presets", headers=auth("u1", "t1")
    )
    assert response.status_code == 200
    presets = response.json()["data"]
    assert len(presets) == 14
    assert {preset["story_id"] for preset in presets} >= {
        "US-210",
        "US-246",
        "US-249",
        "US-254",
    }


async def test_validation_errors_use_envelope(client, bundle, auth) -> None:
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    bad_cron = await client.post(
        "/api/v1/subscriptions", json=_payload(cron="bad"), headers=headers
    )
    assert bad_cron.status_code == 400
    assert bad_cron.json()["error"]["code"] == "VALIDATION_ERROR"
    extra = await client.post(
        "/api/v1/subscriptions", json={**_payload(), "owner_uid": "u2"}, headers=headers
    )
    assert extra.status_code == 400
    missing_tenant = await client.post(
        "/api/v1/subscriptions", json=_payload(), headers=auth("u1", "t9")
    )
    assert missing_tenant.status_code == 404


async def test_manual_trigger_endpoint_submits_as_owner(
    settings, bundle, clock, auth
) -> None:
    await seed_tenant(bundle, "t1", "u1")
    app, service, fake = _build_app(settings, bundle, clock)
    async with await _client_for(app) as client:
        headers = auth("u1", "t1")
        created = await client.post(
            "/api/v1/subscriptions", json=_payload(), headers=headers
        )
        sub_id = created.json()["data"]["id"]
        response = await client.post(
            f"/api/v1/subscriptions/{sub_id}/trigger", headers=headers
        )
        assert response.status_code == 202, response.text
        assert response.json()["data"]["task_id"] == "task-1"
        assert len(fake.calls) == 1
        assert fake.calls[0]["principal"].uid == "u1"
        assert fake.calls[0]["request"].workflow_id == "US-210"
        other = await client.post(
            f"/api/v1/subscriptions/{sub_id}/trigger", headers=auth("u2", "t1")
        )
        assert other.status_code == 404


async def test_internal_trigger_due_endpoint_runs_due_subscriptions(
    settings, bundle, clock, auth
) -> None:
    await seed_tenant(bundle, "t1", "u1")
    app, service, fake = _build_app(settings, bundle, clock)
    record = await service.create(
        principal=Principal(uid="u1", tenant_id="t1", role="employee"),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    clock.set(record.next_run_at)

    app.dependency_overrides[require_service] = _service_principal
    async with await _client_for(app) as client:
        response = await client.post("/internal/v1/subscriptions/trigger-due")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["submitted"][0]["subscription_id"] == record.id
        assert data["submitted"][0]["task_id"] == "task-1"
    assert len(fake.calls) == 1


async def test_trigger_due_endpoint_requires_service_token(client, bundle, auth) -> None:
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/internal/v1/subscriptions/trigger-due", headers=auth("u1", "t1")
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_update_unknown_field_is_rejected(client, bundle, auth) -> None:
    await seed_tenant(bundle, "t1", "u1")
    created = await client.post(
        "/api/v1/subscriptions", json=_payload(), headers=auth("u1", "t1")
    )
    sub_id = created.json()["data"]["id"]
    response = await client.patch(
        f"/api/v1/subscriptions/{sub_id}",
        json={"owner_uid": "u2"},
        headers=auth("u1", "t1"),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_cron_trigger_submits_real_workflow_task(
    client, app, bundle, auth, clock
) -> None:
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    created = await client.post(
        "/api/v1/subscriptions",
        json={
            "workflow_id": "US-333",
            "cron": "* * * * *",
            "timezone": "UTC",
            "params": {
                "project_space": "mfg/mfg/planning",
                "domain_cell": "mfg",
                "orders_uri": "https://plm.example.com/orders.csv",
                "capacity_uri": "https://mes.example.com/capacity.csv",
                "material_uri": "https://scm.example.com/material.csv",
            },
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    next_run_at = datetime.fromisoformat(created.json()["data"]["next_run_at"])
    clock.set(next_run_at)
    app.dependency_overrides[require_service] = _service_principal
    response = await client.post("/internal/v1/subscriptions/trigger-due")
    assert response.status_code == 200, response.text
    body = response.json()["data"]
    submitted = body["submitted"]
    assert len(submitted) == 1, body
    task_id = submitted[0]["task_id"]
    task = await bundle.tasks.get(task_id)
    assert task is not None
    assert task.owner_uid == "u1" and task.tenant_id == "t1"
    assert task.task_type.value == "data"
    assert task.params["workflow_id"] == "US-333"
    assert task.params["project_space"] == "mfg/mfg/planning"
    second = await client.post("/internal/v1/subscriptions/trigger-due")
    assert second.json()["data"]["submitted"] == []


async def test_enable_after_disable_recomputes_next_run(
    client, bundle, auth, clock
) -> None:
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    created = await client.post(
        "/api/v1/subscriptions",
        json=_payload(cron="0 9 * * 1", timezone="UTC"),
        headers=headers,
    )
    sub_id = created.json()["data"]["id"]
    first_run = datetime.fromisoformat(created.json()["data"]["next_run_at"])
    disabled = await client.patch(
        f"/api/v1/subscriptions/{sub_id}",
        json={"enabled": False},
        headers=headers,
    )
    assert disabled.json()["data"]["next_run_at"] is None
    clock.advance(days=7)
    enabled = await client.patch(
        f"/api/v1/subscriptions/{sub_id}",
        json={"enabled": True},
        headers=auth("u1", "t1"),
    )
    next_run_at = datetime.fromisoformat(enabled.json()["data"]["next_run_at"])
    assert next_run_at > first_run
    assert next_run_at > clock.now()