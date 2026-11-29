"""PAT REST lifecycle: one-time plaintext, hashing, scopes, expiry, revocation."""

from __future__ import annotations

from datetime import UTC, datetime

from services.apiserver.app import create_app
from services.apiserver.auth.pat import hash_token
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, make_settings
from tests.unit.pats.conftest import (
    VAULT_KEY,
    bearer,
    create_pat,
    seed_employee,
)
from tidal.org import Membership


async def _create(client, auth, **kwargs):
    response = await create_pat(client, auth("emp1", "t1"), **kwargs)
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def test_create_returns_plaintext_once_and_stores_hash(
    client, bundle, auth
):
    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read", "tasks:write"])
    token = data["token"]
    assert token.startswith("pat_emp1_")
    record = await bundle.pats.get_by_hash(hash_token(token))
    assert record is not None
    assert record.token_hash == hash_token(token)
    assert record.token_hash != token
    assert record.scopes == ("tasks:read", "tasks:write")

    listing = await client.get("/api/v1/auth/pats", headers=auth("emp1", "t1"))
    assert listing.status_code == 200
    rows = listing.json()["data"]
    assert len(rows) == 1
    assert "token" not in rows[0]
    assert "token_hash" not in rows[0]
    assert token not in listing.text
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "pat.created" in [entry.action for entry in entries]


async def test_pat_authenticates_rest_and_is_audited(client, bundle, auth):
    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read"])
    me = await client.get("/api/v1/auth/me", headers=bearer(data["token"]))
    assert me.status_code == 200
    assert me.json()["data"]["uid"] == "emp1"
    assert me.json()["data"]["scopes"] == ["tasks:read"]

    listed = await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    assert listed.status_code == 200

    record = await bundle.pats.get(data["pat"]["id"])
    assert record is not None and record.last_used_at is not None
    entries, _ = await bundle.audits.query(None, 1, 50)
    used = [entry for entry in entries if entry.action == "pat.used"]
    assert len(used) >= 2
    assert used[0].payload["method"] in {"GET"}


async def test_pat_scope_denies_unrelated_operations(client, bundle, auth):
    await seed_employee(bundle)
    read_only = await _create(client, auth, scopes=["tasks:read"])
    submit = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "code_dev",
            "title": "x",
            "params": {
                "repo_url": "https://github.com/e/r",
                "instruction": "fix",
            },
        },
        headers=bearer(read_only["token"]),
    )
    assert submit.status_code == 403
    assert submit.json()["error"]["code"] == "PAT_SCOPE_DENIED"

    connectors = await client.get(
        "/api/v1/mcp/my-connectors", headers=bearer(read_only["token"])
    )
    assert connectors.status_code == 403
    assert connectors.json()["error"]["code"] == "PAT_SCOPE_DENIED"

    unlisted = await client.get(
        "/api/v1/tenants", headers=bearer(read_only["token"])
    )
    assert unlisted.status_code == 403
    assert unlisted.json()["error"]["code"] == "PAT_SCOPE_DENIED"


async def test_write_scope_allows_task_submission(client, bundle, auth):
    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read", "tasks:write"])
    response = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "code_dev",
            "title": "canonical",
            "params": {
                "repo_url": "https://github.com/e/r",
                "instruction": "fix",
            },
        },
        headers=bearer(data["token"]),
    )
    assert response.status_code == 201, response.text


async def test_expired_pat_is_rejected_and_revoked(client, bundle, auth, clock):
    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read"], expires_in_days=1)
    assert (
        await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    ).status_code == 200
    clock.advance(days=2)
    expired = await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    assert expired.status_code == 401
    assert expired.json()["error"]["code"] == "TOKEN_INVALID"
    record = await bundle.pats.get(data["pat"]["id"])
    assert record is not None and record.revoked


async def test_revoked_pat_stops_working_immediately(client, bundle, auth):
    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read"])
    deleted = await client.delete(
        f"/api/v1/auth/pats/{data['pat']['id']}", headers=auth("emp1", "t1")
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["revoked"] is True
    rejected = await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    assert rejected.status_code == 401


async def test_cross_user_pat_operations_are_isolated(client, bundle, auth):
    await seed_employee(bundle, "emp1", "t1")
    await seed_employee(bundle, "emp2", "t2")
    data = await _create(client, auth, scopes=["tasks:read"])
    other_list = await client.get("/api/v1/auth/pats", headers=auth("emp2", "t2"))
    assert other_list.json()["data"] == []
    denied = await client.delete(
        f"/api/v1/auth/pats/{data['pat']['id']}", headers=auth("emp2", "t2")
    )
    assert denied.status_code == 404
    still_valid = await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    assert still_valid.status_code == 200


async def test_unknown_scope_and_bad_ttl_are_rejected(client, bundle, auth):
    await seed_employee(bundle)
    headers = auth("emp1", "t1")
    unknown = await client.post(
        "/api/v1/auth/pats",
        json={"name": "bad", "scopes": ["root:everything"]},
        headers=headers,
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "VALIDATION_ERROR"
    too_long = await client.post(
        "/api/v1/auth/pats",
        json={"name": "bad", "scopes": ["tasks:read"], "expires_in_days": 4000},
        headers=headers,
    )
    assert too_long.status_code == 400


async def test_pat_count_limit(clock):
    from httpx import ASGITransport, AsyncClient

    from tests.unit.apiserver.conftest import headers_for

    settings = make_settings(pat_max_per_user=2)
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_employee(bundle)
    headers = headers_for(settings, FixedClock(), "emp1", "t1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        for index in range(2):
            assert (
                await create_pat(client, headers, name=f"pat-{index}")
            ).status_code == 201
        blocked = await create_pat(client, headers, name="pat-overflow")
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "CONFLICT"


async def test_pat_cannot_mint_wider_scopes(client, bundle, auth):
    await seed_employee(bundle)
    parent = await _create(
        client, auth, scopes=["tasks:read", "pats:manage"], expires_in_days=2
    )
    parent_headers = bearer(parent["token"])
    narrower = await client.post(
        "/api/v1/auth/pats",
        json={"name": "child", "scopes": ["tasks:read"], "expires_in_days": 30},
        headers=parent_headers,
    )
    assert narrower.status_code == 201, narrower.text
    child = await bundle.pats.get(narrower.json()["data"]["pat"]["id"])
    parent_record = await bundle.pats.get(parent["pat"]["id"])
    assert child is not None and parent_record is not None
    assert child.expires_at <= parent_record.expires_at

    wider = await client.post(
        "/api/v1/auth/pats",
        json={"name": "wider", "scopes": ["credentials:write"]},
        headers=parent_headers,
    )
    assert wider.status_code == 403
    assert wider.json()["error"]["code"] == "PAT_SCOPE_DENIED"


async def test_identity_offboard_event_revokes_pat(
    client, bundle, auth, settings, clock
):
    from services.apiserver.auth.jwt import issue_token

    await seed_employee(bundle)
    data = await _create(client, auth, scopes=["tasks:read"])
    service_token, _ = issue_token(
        settings,
        uid="svc-identity",
        tenant_id="platform",
        role="platform-admin",
        now=clock.now(),
        service="identity",
    )
    event = {
        "event_id": "offboard-emp1",
        "kind": "offboard",
        "uid": "emp1",
        "occurred_at": clock.now().isoformat(),
        "reason": "offboard",
    }
    response = await client.post(
        "/internal/v1/identity/events",
        json=event,
        headers=bearer(service_token),
    )
    assert response.status_code == 200, response.text
    rejected = await client.get("/api/v1/tasks", headers=bearer(data["token"]))
    assert rejected.status_code == 401
    record = await bundle.pats.get(data["pat"]["id"])
    assert record is not None and record.revoked
    entries, _ = await bundle.audits.query(None, 1, 100)
    assert "pat.revoked_prefix" in [entry.action for entry in entries]


async def test_offboarded_membership_revokes_tokens(clock):
    from tidal.adapters.memory_org import MemoryOrgDirectory

    directory = MemoryOrgDirectory()
    await directory.save_membership(
        Membership(
            uid="emp1",
            org_unit_id="bu-1",
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
            status="terminated",
        )
    )
    settings = make_settings(
        vault_master_key_ref=VAULT_KEY,
        credential_allowed_hosts=["mcp.example.com"],
        vault_platform_admins=["root"],
    )
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle, org_directory=directory)
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        from tests.unit.apiserver.conftest import headers_for
        from tests.unit.pats.conftest import create_pat

        await seed_employee(bundle)
        created = await create_pat(
            client, headers_for(settings, FixedClock(), "emp1", "t1")
        )
        token = created.json()["data"]["token"]
        denied = await client.get("/api/v1/tasks", headers=bearer(token))
        assert denied.status_code == 401
        record = await bundle.pats.get_by_hash(hash_token(token))
        assert record is not None and record.revoked
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "pat.revoked_prefix" in [entry.action for entry in entries]