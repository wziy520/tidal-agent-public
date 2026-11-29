"""E1/E2/E3 enterprise routes are mounted and wired to real services."""

from __future__ import annotations

from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.deps import get_current_user, require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.memory import memory_bundle
from tests.conftest import make_task
from tests.unit.apiserver.conftest import FixedClock, make_settings
from tidal.lease import LeaseStatus
from tidal.org import OrgKind, OrgUnit

ADMIN = Principal(uid="admin", tenant_id="tenant-1", role="platform-admin")
SERVICE = Principal(
    uid="svc-identity", tenant_id="platform", role="platform-admin", service="identity"
)


def _app(clock: FixedClock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(
        settings, bundle, anchor_audit_writes=True, org_directory=None
    )
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    app.dependency_overrides[require_service] = lambda: SERVICE
    return app


async def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_audit_write_path_anchors_previous_day_and_serves_proof() -> None:
    clock = FixedClock()
    app = _app(clock)
    audit = app.state.audit_service
    await audit.append(
        tenant_id="tenant-1",
        actor="u1",
        action="test.first",
        resource_type="task",
        resource_id="t1",
    )
    clock.advance(days=1)
    await audit.append(
        tenant_id="tenant-1",
        actor="u1",
        action="test.second",
        resource_type="task",
        resource_id="t2",
    )
    entries, _ = await app.state.repos.audits.query(None, 1, 100)
    first = next(entry for entry in entries if entry.action == "test.first")
    anchor = await app.state.audit_anchor_service.repo.latest_anchor(
        first.ts.date()
    )
    assert anchor is not None and anchor.count == 1

    async with await _client(app) as api:
        proof = await api.get(f"/api/v1/audit/proof/{first.entry_id}")
        assert proof.status_code == 200, proof.text
        data = proof.json()["data"]
        assert data["anchor_id"] == anchor.anchor_id
        assert data["root"] == anchor.root

        verified = await api.post(
            "/internal/v1/audit/verify",
            json={"hashes": [first.hash], "anchor_id": anchor.anchor_id},
        )
        assert verified.status_code == 200, verified.text
        assert verified.json()["data"]["valid"] is True


async def test_scim_onboard_then_offboard_revokes_live_lease() -> None:
    clock = FixedClock()
    app = _app(clock)
    await app.state.org_directory.save(
        OrgUnit(id="bu-auto", kind=OrgKind.BU, name="auto", path="bu-auto")
    )
    await app.state.repos.tasks.save(
        make_task(
            id="task-1",
            tenant_id="tenant-1",
            owner_uid="u1",
            created_at=clock.now(),
            updated_at=clock.now(),
        )
    )
    lease = await app.state.lease_service.issue(
        "cred-1", task_id="task-1", owner_uid="u1", ttl_s=600
    )
    onboard = {
        "event_id": "evt-onboard-1",
        "kind": "onboard",
        "uid": "u1",
        "occurred_at": clock.now().isoformat(),
        "org_unit_id": "bu-auto",
    }
    offboard = {
        "event_id": "evt-offboard-1",
        "kind": "offboard",
        "uid": "u1",
        "occurred_at": (clock.now() + timedelta(minutes=1)).isoformat(),
        "reason": "resignation",
    }
    async with await _client(app) as api:
        first = await api.post("/internal/v1/identity/events", json=onboard)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["status"] == "completed"
        replay = await api.post("/internal/v1/identity/events", json=onboard)
        assert replay.json()["data"]["status"] == "replayed"
        gone = await api.post("/internal/v1/identity/events", json=offboard)
        assert gone.status_code == 200, gone.text
        assert gone.json()["data"]["leases_revoked"] == 1

    stored = await app.state.lease_service.repo.get(lease.lease_id)
    assert stored.status is LeaseStatus.REVOKED
    membership = await app.state.org_directory.by_uid("u1")
    assert membership.status == "terminated"


async def test_model_keys_router_issues_and_revokes_virtual_keys() -> None:
    clock = FixedClock()
    app = _app(clock)
    root = await app.state.virtual_key_registry.issue_root(
        owner_uid="ops", ttl_s=3600
    )
    async with await _client(app) as api:
        issued = await api.post(
            "/internal/v1/model-keys",
            json={
                "parent_token": root.token,
                "owner_uid": "admin",
                "tenant_id": "tenant-1",
                "allowed_models": ["m1"],
                "ttl_s": 600,
            },
        )
        assert issued.status_code == 201, issued.text
        key_id = issued.json()["data"]["key"]["key_id"]
        revoked = await api.post(f"/internal/v1/model-keys/{key_id}/revoke")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["data"]["revoked"] == 1