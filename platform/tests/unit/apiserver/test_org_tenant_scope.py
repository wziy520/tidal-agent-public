"""Tenant admins only administer their own org subtree (no global ABAC writes)."""

from __future__ import annotations

from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.adapters.memory_org import MemoryOrgDirectory
from tidal.org import Membership, OrgKind, OrgUnit

BASE = "bu-1"
FOREIGN = "bu-2"


def _unit(unit_id: str, parent_id: str | None, path: str) -> OrgUnit:
    return OrgUnit(
        id=unit_id,
        parent_id=parent_id,
        kind=OrgKind.BU if parent_id else OrgKind.GROUP,
        name=unit_id,
        path=path,
    )


async def _setup(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "owner")
    tenant = await bundle.tenants.get("t1")
    assert tenant is not None
    await bundle.tenants.save(tenant.model_copy(update={"org_unit_id": BASE}))
    directory = MemoryOrgDirectory()
    await directory.save(_unit("group", None, "group"))
    await directory.save(_unit(BASE, "group", f"group/{BASE}"))
    await directory.save(_unit(FOREIGN, "group", f"group/{FOREIGN}"))
    await directory.save_membership(
        Membership(
            uid="u1",
            org_unit_id=BASE,
            valid_from=clock.now() - timedelta(days=1),
        )
    )
    await directory.save_membership(
        Membership(
            uid="u2",
            org_unit_id=FOREIGN,
            valid_from=clock.now() - timedelta(days=1),
        )
    )
    app = create_app(settings, bundle, org_directory=directory)
    return settings, app


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


def _member_payload(unit_id: str) -> dict:
    return {"org_unit_id": unit_id}


def _grant_payload(uid: str, now) -> dict:
    return {
        "uid": uid,
        "role": "viewer",
        "data_levels": ["L1"],
        "sponsor": "sponsor",
        "expires_at": (now + timedelta(days=30)).isoformat(),
    }


async def test_tenant_admin_cannot_move_or_read_foreign_members(clock):
    settings, app = await _setup(clock)
    admin = headers_for(settings, clock, "admin1", "t1", role="tenant-admin")
    async with _client(app) as client:
        pull_in = await client.put(
            "/api/v1/org/members/u2", json=_member_payload(BASE), headers=admin
        )
        assert pull_in.status_code == 403
        move_out = await client.put(
            "/api/v1/org/members/u1", json=_member_payload(FOREIGN), headers=admin
        )
        assert move_out.status_code == 403
        own = await client.put(
            "/api/v1/org/members/u1", json=_member_payload(BASE), headers=admin
        )
        assert own.status_code == 200
        foreign_read = await client.get("/api/v1/org/members/u2", headers=admin)
        assert foreign_read.status_code == 403
        own_read = await client.get("/api/v1/org/members/u1", headers=admin)
        assert own_read.status_code == 200


async def test_tenant_admin_grants_are_subtree_scoped(clock):
    settings, app = await _setup(clock)
    admin = headers_for(settings, clock, "admin1", "t1", role="tenant-admin")
    root = headers_for(settings, clock, "root", "platform", role="platform-admin")
    async with _client(app) as client:
        foreign = await client.post(
            "/api/v1/projects/p1/grants",
            json=_grant_payload("u2", clock.now()),
            headers=admin,
        )
        assert foreign.status_code == 403
        owned = await client.post(
            "/api/v1/projects/p1/grants",
            json=_grant_payload("u1", clock.now()),
            headers=admin,
        )
        assert owned.status_code == 201
        platform = await client.put(
            "/api/v1/org/members/u2", json=_member_payload(BASE), headers=root
        )
        assert platform.status_code == 200


async def test_tenant_without_org_binding_fails_closed(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "owner")
    directory = MemoryOrgDirectory()
    await directory.save(_unit("group", None, "group"))
    await directory.save(_unit(BASE, "group", f"group/{BASE}"))
    app = create_app(settings, bundle, org_directory=directory)
    admin = headers_for(settings, clock, "admin1", "t1", role="tenant-admin")
    async with _client(app) as client:
        response = await client.put(
            "/api/v1/org/members/newbie",
            json=_member_payload(BASE),
            headers=admin,
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"