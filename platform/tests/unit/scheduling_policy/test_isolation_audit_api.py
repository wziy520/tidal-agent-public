"""E7a: distribution isolation-audit API and failure alerting."""

from __future__ import annotations

from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, headers_for, make_settings

SETTINGS = make_settings()


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


@asynccontextmanager
async def make_client():
    clock = FixedClock()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(SETTINGS, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield app, bundle, client


async def _append_distribution(
    app,
    *,
    owner="u1",
    verified=True,
    state="delivered",
    record_id=None,
    reason=None,
):
    distribution_id = record_id or f"d-{owner}"
    payload = {
        "distribution_id": distribution_id,
        "task_id": "t" * 32,
        "owner_uid": owner,
        "credential_id": f"cred-{owner}",
        "host": "git.example.com",
        "scope": {"repo": "org/repo"},
        "owner_bind_verified": verified,
        "state": state,
        "kind": "git_push",
    }
    if reason is not None:
        payload["reason"] = reason
    await app.state.audit_service.append(
        tenant_id="t1",
        actor=owner,
        action=f"distribution.{state}",
        resource_type="distribution",
        resource_id=distribution_id,
        payload=payload,
    )


async def test_isolation_audit_lists_verified_and_blocks_failures() -> None:
    async with make_client() as (app, _bundle, client):
        await _append_distribution(app, owner="u1", verified=True)
        await _append_distribution(app, owner="u2", verified=False, state="failed")
        response = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("aud", "taud", "auditor"),
        )
        assert response.status_code == 200
        body = response.json()
        assert body["meta"]["total"] == 2
        assert body["meta"]["alerts"] == 1
        rows = body["data"]
        assert {row["owner_uid"] for row in rows} == {"u1", "u2"}
        blocked = [row for row in rows if row["result"] == "blocked"]
        assert len(blocked) == 1
        assert blocked[0]["owner_uid"] == "u2"
        assert blocked[0]["owner_bind_verified"] is False
        assert blocked[0]["scope"] == '{"repo":"org/repo"}'


async def test_isolation_audit_filters_and_paginates() -> None:
    async with make_client() as (app, _bundle, client):
        await _append_distribution(app, owner="alice", verified=True, record_id="d-alice")
        await _append_distribution(app, owner="bob", verified=True, record_id="d-bob-ok")
        await _append_distribution(
            app,
            owner="bob",
            verified=False,
            state="failed",
            record_id="d-bob-bad",
        )
        headers = auth("aud", "taud", "auditor")
        by_owner = await client.get(
            "/api/v1/distributions/isolation-audit?owner_uid=bo",
            headers=headers,
        )
        assert by_owner.json()["meta"]["total"] == 2
        by_verified = await client.get(
            "/api/v1/distributions/isolation-audit?owner_bind_verified=false",
            headers=headers,
        )
        assert by_verified.json()["meta"]["total"] == 1
        assert by_verified.json()["data"][0]["owner_uid"] == "bob"
        by_result = await client.get(
            "/api/v1/distributions/isolation-audit?result=delivered&limit=1&page=2",
            headers=headers,
        )
        body = by_result.json()
        assert body["meta"] == {"total": 2, "page": 2, "limit": 1, "alerts": 0}
        assert len(body["data"]) == 1


async def test_isolation_audit_platform_admin_allowed_others_denied() -> None:
    async with make_client() as (app, _bundle, client):
        await _append_distribution(app)
        admin = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        employee = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("emp1", "t1", "employee"),
        )
        tenant_admin = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("ta", "t1", "tenant-admin"),
        )
        assert admin.status_code == 200
        assert employee.status_code == 403
        assert tenant_admin.status_code == 403


async def test_isolation_audit_ignores_non_distribution_events() -> None:
    async with make_client() as (app, _bundle, client):
        await app.state.audit_service.append(
            tenant_id="t1",
            actor="u1",
            action="task.submitted",
            resource_type="task",
            resource_id="t" * 32,
            payload={"owner_uid": "u1"},
        )
        await _append_distribution(app)
        response = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        rows = response.json()["data"]
        assert len(rows) == 1
        assert rows[0]["owner_uid"] == "u1"


async def test_isolation_audit_deduplicates_by_record() -> None:
    async with make_client() as (app, _bundle, client):
        await _append_distribution(app, owner="u1", state="distributing")
        await _append_distribution(app, owner="u1", verified=True, state="delivered")
        response = await client.get(
            "/api/v1/distributions/isolation-audit",
            headers=auth("admin", "tadmin", "platform-admin"),
        )
        rows = response.json()["data"]
        assert len(rows) == 1
        assert rows[0]["result"] == "delivered"