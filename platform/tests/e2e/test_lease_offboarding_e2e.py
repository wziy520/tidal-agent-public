"""E3E2E: credential lease issue → renew → SCIM offboarding revocation."""

from __future__ import annotations

import base64

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.jwt import issue_token
from services.apiserver.repository.memory import memory_bundle
from tests.conftest import make_task
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
)
from tidal.errors import ForbiddenError
from tidal.lease import LeaseStatus
from tidal.statemachine import TaskState

KEY = base64.b64encode(b"\x33" * 32).decode()
SCOPE = {"repo": "org/repo", "branch": "main"}


def _settings():
    return make_settings(
        vault_master_key_ref=KEY,
        credential_allowed_hosts=["git.example.com"],
        credential_require_allowlist=True,
    )


async def test_lease_renew_then_offboarding_revokes_everything() -> None:
    clock = FixedClock()
    settings = _settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    task = make_task(
        id="task-lease-1",
        tenant_id="tenant-1",
        owner_uid="u-1",
        state=TaskState.RUNNING,
        created_at=clock.now(),
        updated_at=clock.now(),
        started_at=clock.now(),
    )
    await app.state.repos.tasks.save(task)
    employee = headers_for(settings, clock, "u-1", "tenant-1", role="tenant-admin")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as api:
        registered = await api.post(
            "/api/v1/credentials",
            json={
                "purpose": "git_push",
                "host": "git.example.com",
                "scope": SCOPE,
                "secret": "git-secret-0123456789",
            },
            headers=employee,
        )
        assert registered.status_code == 201, registered.text
        credential_id = registered.json()["data"]["id"]

        # The runner/distributor obtains the secret, which issues a lease.
        async with app.state.vault.use(
            credential_id, task_id=task.id, owner_uid="u-1"
        ):
            pass
        listed = await api.get(
            f"/api/v1/credentials/{credential_id}/leases", headers=employee
        )
        assert listed.status_code == 200, listed.text
        lease = listed.json()["data"][0]
        assert lease["status"] == LeaseStatus.ACTIVE.value

        clock.advance(seconds=60)
        renewed = await api.post(
            f"/api/v1/credentials/{credential_id}/leases/{lease['lease_id']}/renew",
            headers=employee,
        )
        assert renewed.status_code == 200, renewed.text
        assert renewed.json()["data"]["renew_count"] == 1

        token, _ = issue_token(
            settings,
            uid="svc-identity",
            tenant_id="platform",
            role="platform-admin",
            now=clock.now(),
            service="identity-sync",
        )
        offboard = await api.post(
            "/internal/v1/identity/events",
            json={
                "event_id": "evt-offboard-lease",
                "kind": "offboard",
                "uid": "u-1",
                "occurred_at": clock.now().isoformat(),
                "reason": "resignation",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert offboard.status_code == 200, offboard.text
        assert offboard.json()["data"]["leases_revoked"] == 1

        after = await api.get(
            f"/api/v1/credentials/{credential_id}/leases", headers=employee
        )
        assert after.json()["data"][0]["status"] == LeaseStatus.REVOKED.value

        denied = await api.post(
            f"/api/v1/credentials/{credential_id}/leases/{lease['lease_id']}/renew",
            headers=employee,
        )
        assert denied.status_code == 403

    try:
        async with app.state.vault.use(
            credential_id, task_id=task.id, owner_uid="u-1"
        ):
            raise AssertionError("revoked lease must never yield a secret")
    except ForbiddenError as exc:
        assert exc.code in {"lease_revoked", "policy_denied"}

    entries, _ = await app.state.repos.audits.query(None, 1, 100)
    actions = {entry.action for entry in entries}
    assert {
        "credential.lease_issued",
        "credential.lease_renewed",
        "credential.lease_revoke_prefix",
        "identity.offboard",
    } <= actions