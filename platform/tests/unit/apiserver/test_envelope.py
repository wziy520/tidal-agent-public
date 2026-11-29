"""T-02: uniform envelope middleware regressions."""

from __future__ import annotations

import json

from starlette.responses import Response

from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_tenant,
)


async def test_success_envelope(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get("/api/v1/auth/me", headers=auth("u1", "t1"))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"success", "data", "error", "meta"}
    assert body["success"] is True
    assert body["error"] is None and body["meta"] is None


async def test_pagination_meta(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get(
        "/api/v1/tasks?page=2&limit=5", headers=auth("u1", "t1")
    )
    body = response.json()
    assert body["meta"] == {"total": 0, "page": 2, "limit": 5}
    assert body["data"] == []


async def test_error_envelope(client):
    response = await client.get("/api/v1/tasks")
    assert response.status_code == 401
    assert response.json() == {
        "success": False,
        "data": None,
        "error": {"code": "AUTH_REQUIRED", "message": "missing credentials"},
        "meta": None,
    }


async def test_submit_not_double_wrapped(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u1", "t1")
    )
    assert response.status_code == 201
    body = response.json()
    assert body["success"] is True
    assert "success" not in body["data"]
    assert body["data"]["state"] == "QUEUED"


async def test_204_is_not_enveloped(app, client):
    async def empty() -> Response:
        return Response(status_code=204)

    app.router.add_api_route("/test-empty", empty, methods=["GET"])
    response = await client.get("/test-empty")
    assert response.status_code == 204
    assert response.content == b""


async def test_csv_bypasses_envelope(app, client, bundle, auth, clock):
    await seed_tenant(bundle, "t1", "u1")
    # P1-3: seed the dev user's membership; missing membership is suspended.
    from datetime import timedelta

    from tidal.org import Membership

    await app.state.org_directory.save_membership(
        Membership(
            uid="u1",
            org_unit_id="dept-1",
            valid_from=clock.now() - timedelta(days=1),
        )
    )
    response = await client.get(
        "/api/v1/usage/daily?format=csv", headers=auth("u1", "t1")
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.text.startswith("﻿date,tenant_id,task_count")
    assert '"success":' not in response.text


async def test_mcp_bypasses_envelope(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/mcp/tidal",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
        headers=auth("u1", "t1"),
    )
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert "success" not in body
    assert len(body["result"]["tools"]) == 11


async def test_health_bypasses_envelope(client):
    body = (await client.get("/healthz")).json()
    assert "success" not in body
    assert body == {"status": "ok"}


async def test_unhandled_json_is_wrapped(client, app):
    async def plain() -> dict:
        return {"hello": "world"}

    app.router.add_api_route("/api/v1/test-plain", plain, methods=["GET"])
    response = await client.get("/api/v1/test-plain")
    body = response.json()
    assert body["success"] is True
    assert body["data"] == {"hello": "world"}


async def test_json_array_is_enveloped(client, app):
    async def array_payload() -> list[int]:
        return [1, 2, 3]

    app.router.add_api_route("/api/v1/test-array", array_payload, methods=["GET"])
    response = await client.get("/api/v1/test-array")
    body = response.json()
    assert body["success"] is True
    assert body["data"] == [1, 2, 3]
    assert body["error"] is None


async def test_request_id_passthrough(client):
    response = await client.get(
        "/healthz", headers={"X-Request-ID": "trace-abc"}
    )
    assert response.headers["x-request-id"] == "trace-abc"


async def test_security_headers(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get("/api/v1/auth/me", headers=auth("u1", "t1"))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


def test_envelope_key_detection_util():
    from services.apiserver.envelopes import is_envelope, paginated

    assert is_envelope(json.loads(json.dumps(paginated([], 0, 1, 20))))
    assert not is_envelope({"data": 1})