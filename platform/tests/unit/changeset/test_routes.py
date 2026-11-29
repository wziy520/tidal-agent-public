"""Distributor plan API: envelopes, owner binding, 403/409 (E4-T6)."""

from __future__ import annotations

import httpx
from httpx import ASGITransport

from services.distributor.app import create_app
from services.distributor.config import DistributorSettings
from tests.unit.changeset.conftest import Stack

TOKEN = "distributor-service-token"
SPEC_YAML = """
version: v1
repos: [org/a, org/b, org/c]
base_branch: main
head_branch_template: "tidal/{task_id}/{repo_name}"
change_source: artifact:patch.diff
draft: true
"""


def _app(stack: Stack):
    settings = DistributorSettings(service_token=TOKEN)
    return create_app(  # type: ignore[arg-type] - legacy service unused here
        object(), settings, changesets=stack.service
    )


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def _headers(owner: str | None = "u-1") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if owner is not None:
        headers["X-Tidal-Owner"] = owner
    return headers


async def test_create_plan_returns_preview_and_envelope(stack: Stack) -> None:
    await stack.register_credential()
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        response = await client.post(
            "/api/v1/distribution-plans",
            json={
                "owner_uid": "u-1",
                "task_id": task.id,
                "spec_yaml": SPEC_YAML,
            },
            headers=_headers(None),
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["success"] is True and body["error"] is None
        assert body["data"]["plan"]["state"] == "previewed"
        assert len(body["data"]["preview"]["entries"]) == 3
        assert body["data"]["preview"]["errors"] == 0
        plan_id = body["data"]["plan"]["plan_id"]

        listed = await client.get(
            f"/api/v1/distribution-plans/{plan_id}", headers=_headers()
        )
        assert listed.status_code == 200
        assert listed.json()["data"]["changesets"] == []


async def test_owner_binding_and_auth_codes(stack: Stack) -> None:
    await stack.register_credential()
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        plan_id = created.json()["data"]["plan"]["plan_id"]

        missing_owner = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers(None)
        )
        assert missing_owner.status_code == 403

        wrong_owner = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers("u-2")
        )
        assert wrong_owner.status_code == 403

        no_token = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute",
            headers={"X-Tidal-Owner": "u-1"},
        )
        assert no_token.status_code == 401

        unknown = await client.get(
            "/api/v1/distribution-plans/does-not-exist", headers=_headers()
        )
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "not_found"


async def test_execute_partial_retry_and_cancel_over_http(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        plan_id = created.json()["data"]["plan"]["plan_id"]
        executed = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers()
        )
        assert executed.status_code == 200, executed.text
        data = executed.json()["data"]
        assert data["plan"]["state"] == "partial"
        assert (data["succeeded"], data["failed"]) == (2, 1)
        failed = next(cs for cs in data["changesets"] if cs["state"] == "failed")
        assert failed["error"] == "git host unavailable"

        stack.pusher.failing = set()
        retried = await client.post(
            f"/api/v1/changesets/{failed['changeset_id']}/retry", headers=_headers()
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["state"] == "open"

        # A delivered plan cannot be cancelled.
        cancelled = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/cancel", headers=_headers()
        )
        assert cancelled.status_code == 409


async def test_cancel_draft_plan_skips_targets(stack: Stack) -> None:
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        plan_id = created.json()["data"]["plan"]["plan_id"]
    # No credential => preview has errors; execution is refused before cancel.
    async with _client(_app(stack)) as client:
        executed = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers()
        )
        assert executed.status_code == 409
        cancelled = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/cancel", headers=_headers()
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["data"]["plan"]["state"] == "cancelled"


async def test_invalid_spec_and_validation_errors(stack: Stack) -> None:
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        response = await client.post(
            "/api/v1/distribution-plans",
            json={
                "owner_uid": "u-1",
                "task_id": task.id,
                "spec": {"repos": ["org/a"], "change_source": "script:rm -rf /"},
            },
            headers=_headers(None),
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_error"

        both = await client.post(
            "/api/v1/distribution-plans",
            json={
                "owner_uid": "u-1",
                "task_id": task.id,
                "spec": {"repos": ["org/a"]},
                "spec_yaml": SPEC_YAML,
            },
            headers=_headers(None),
        )
        assert both.status_code == 400


async def test_internal_preview_rejects_cross_owner_task(stack: Stack) -> None:
    task = await stack.add_task(owner="u-9")
    async with _client(_app(stack)) as client:
        response = await client.post(
            f"/internal/v1/plans/{task.id}/preview",
            json={"owner_uid": "u-1", "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        assert response.status_code == 403


async def test_reconcile_endpoint_returns_report() -> None:
    class Source:
        async def status(self, *, repo: str, pr_url: str) -> str | None:
            return "merged"

    stack = Stack(status_source=Source())
    await stack.register_credential()
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        plan_id = created.json()["data"]["plan"]["plan_id"]
        await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers()
        )
        report = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/reconcile", headers=_headers()
        )
        assert report.status_code == 200, report.text
        data = report.json()["data"]
        assert data["merged"] == 3
        assert data["stale"] is False


async def test_changeset_routes_fail_closed_when_not_configured(stack: Stack) -> None:
    settings = DistributorSettings(service_token=TOKEN)
    app = create_app(object(), settings)  # type: ignore[arg-type]
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": "t", "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "service_unavailable"

async def test_missing_service_token_configuration_is_503(stack: Stack) -> None:
    settings = DistributorSettings(service_token="")
    app = create_app(object(), settings, changesets=stack.service)  # type: ignore[arg-type]
    async with _client(app) as client:
        response = await client.get(
            "/api/v1/distribution-plans/x", headers={"X-Tidal-Owner": "u-1"}
        )
        assert response.status_code == 503


async def test_invalid_service_token_is_401(stack: Stack) -> None:
    async with _client(_app(stack)) as client:
        response = await client.get(
            "/api/v1/distribution-plans/x",
            headers={"Authorization": "Bearer wrong", "X-Tidal-Owner": "u-1"},
        )
        assert response.status_code == 401


async def test_repreview_and_internal_preview_succeed(stack: Stack) -> None:
    await stack.register_credential()
    task = await stack.add_task()
    async with _client(_app(stack)) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        plan_id = created.json()["data"]["plan"]["plan_id"]
        refreshed = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/preview", headers=_headers()
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["data"]["plan"]["state"] == "previewed"

    other = await stack.add_task(task_id="b" * 32)
    async with _client(_app(stack)) as client:
        internal = await client.post(
            f"/internal/v1/plans/{other.id}/preview",
            json={"owner_uid": "u-1", "spec_yaml": SPEC_YAML},
            headers=_headers(None),
        )
        assert internal.status_code == 200, internal.text
        assert internal.json()["data"]["preview"]["errors"] == 0
