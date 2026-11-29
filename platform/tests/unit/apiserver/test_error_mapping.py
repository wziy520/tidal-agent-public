"""T-02: domain errors map to the exact HTTP status and stable code."""

from __future__ import annotations

import jwt
import pytest

from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_task,
    seed_tenant,
)
from tidal.statemachine import TaskState


async def test_validation_error_maps_400(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/tasks",
        json={"task_type": "code_dev", "title": "x"},
        headers=auth("u1", "t1"),
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]
    assert all(set(item) == {"loc", "type", "msg"} for item in error["details"])


async def test_missing_bearer_is_401(client):
    response = await client.get("/api/v1/tasks")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_REQUIRED"


async def test_bad_signature_is_token_invalid(client):
    bad = jwt.encode(
        {"sub": "u", "tidal:tenant": "t", "tidal:role": "employee"},
        "wrong-secret",
        algorithm="HS256",
    )
    response = await client.get(
        "/api/v1/tasks", headers={"Authorization": f"Bearer {bad}"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_forbidden(client, bundle, auth):
    await seed_tenant(bundle, "taud", "aud")
    response = await client.post(
        "/api/v1/tasks",
        json=code_dev_payload(),
        headers=auth("aud", "taud", role="auditor"),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_not_found(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get(
        "/api/v1/tasks/does-not-exist", headers=auth("u1", "t1")
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_invalid_transition_maps_409(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.SUCCEEDED
    )
    response = await client.post(
        f"/api/v1/tasks/{task.id}/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"


async def test_unknown_route_is_enveloped_404(client):
    response = await client.get("/api/v1/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_wrong_method_is_enveloped_405(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get(
        "/api/v1/tasks/abc/cancel", headers=auth("u1", "t1")
    )
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


async def test_unhandled_exception_is_internal_without_stack(client, app):
    async def boom() -> None:
        raise RuntimeError("secret database password leaked")

    app.router.add_api_route("/api/v1/boom", boom, methods=["GET"])
    response = await client.get("/api/v1/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "INTERNAL"
    assert "secret" not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    ("raw_deadline", "kind"),
    [("2020-01-01T00:00:00Z", "soft"), ("2026-11-20T13:00:01Z", "hard")],
)
async def test_deadline_validation(client, bundle, auth, raw_deadline, kind):
    await seed_tenant(bundle, "t1", "u1")
    payload = code_dev_payload(deadline=raw_deadline, deadline_kind=kind)
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"

async def test_internal_error_keeps_request_id(client, app):
    async def boom() -> None:
        raise RuntimeError("boom")

    app.router.add_api_route("/api/v1/boom2", boom, methods=["GET"])
    response = await client.get(
        "/api/v1/boom2", headers={"X-Request-ID": "trace-500"}
    )
    assert response.status_code == 500
    assert response.headers["x-request-id"] == "trace-500"
    assert response.json()["error"]["code"] == "INTERNAL"
