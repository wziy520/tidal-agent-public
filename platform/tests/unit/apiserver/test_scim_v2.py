"""D5: native SCIM 2.0 ingress for enterprise IdPs."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, make_settings
from tidal.org import Membership, OrgKind, OrgUnit

SERVICE = Principal(
    uid="svc-idp", tenant_id="platform", role="platform-admin", service="idp-sync"
)
HEADERS = {"Authorization": "Bearer service-token"}


def _app(clock: FixedClock, **settings_overrides):
    settings = make_settings(**settings_overrides)
    app = create_app(settings, memory_bundle(clock=clock.now))
    app.dependency_overrides[require_service] = lambda: SERVICE
    return app


async def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def _seed_unit(app) -> None:
    await app.state.org_directory.save(
        OrgUnit(id="bu-auto", kind=OrgKind.BU, name="auto", path="bu-auto")
    )


async def _seed_members(app, clock: FixedClock, uids: tuple[str, ...]) -> None:
    for uid in uids:
        await app.state.org_directory.save_membership(
            Membership(
                uid=uid,
                org_unit_id="bu-auto",
                title=f"title-{uid}",
                valid_from=clock.now(),
            )
        )


async def test_scim_user_filter_and_pagination() -> None:
    clock = FixedClock()
    app = _app(clock)
    await _seed_unit(app)
    await _seed_members(app, clock, ("u1", "u2", "u3"))

    async with await _client(app) as api:
        page = await api.get(
            "/scim/v2/Users", params={"startIndex": 2, "count": 1}, headers=HEADERS
        )
        assert page.status_code == 200, page.text
        body = page.json()
        assert body["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
        assert body["totalResults"] == 3
        assert body["startIndex"] == 2
        assert body["itemsPerPage"] == 1
        assert body["Resources"][0]["userName"] == "u2"
        assert body["Resources"][0]["schemas"] == [
            "urn:ietf:params:scim:schemas:core:2.0:User"
        ]

        filtered = await api.get(
            "/scim/v2/Users",
            params={"filter": 'userName eq "u3"'},
            headers=HEADERS,
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["totalResults"] == 1
        assert filtered.json()["Resources"][0]["id"] == "u3"

        unsupported = await api.get(
            "/scim/v2/Users",
            params={"filter": 'emails.value eq "x"'},
            headers=HEADERS,
        )
        assert unsupported.status_code == 400


async def test_scim_create_onboards_and_replays_idempotently() -> None:
    clock = FixedClock()
    app = _app(clock)
    await _seed_unit(app)
    payload = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": "u-new",
        "externalId": "hr-9001",
        "active": True,
        "title": "Engineer",
        "urn:tidal:params:scim:schemas:extension:2.0:User": {"orgUnitId": "bu-auto"},
    }
    idem = {**HEADERS, "Idempotency-Key": "idem-onboard-1"}

    async with await _client(app) as api:
        created = await api.post("/scim/v2/Users", json=payload, headers=idem)
        assert created.status_code == 201, created.text
        assert created.json()["meta"]["tidalStatus"] == "completed"

        replay = await api.post("/scim/v2/Users", json=payload, headers=idem)
        assert replay.status_code == 200, replay.text
        assert replay.json()["meta"]["tidalStatus"] == "replayed"

        changed = dict(payload, title="Different")
        conflict = await api.post("/scim/v2/Users", json=changed, headers=idem)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

        membership = await app.state.org_directory.by_uid("u-new")
        assert membership is not None and membership.title == "Engineer"


async def test_scim_patch_deactivate_offboards_and_delete_is_idempotent() -> None:
    clock = FixedClock()
    app = _app(clock)
    await _seed_unit(app)
    await _seed_members(app, clock, ("u1",))
    patch = {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "replace", "path": "active", "value": False}],
    }
    async with await _client(app) as api:
        deactivated = await api.patch(
            "/scim/v2/Users/u1",
            json=patch,
            headers={**HEADERS, "Idempotency-Key": "idem-offboard-1"},
        )
        assert deactivated.status_code == 200, deactivated.text
        assert deactivated.json()["active"] is False
        membership = await app.state.org_directory.by_uid("u1")
        assert membership is not None and membership.status == "terminated"

        replay = await api.patch(
            "/scim/v2/Users/u1",
            json=patch,
            headers={**HEADERS, "Idempotency-Key": "idem-offboard-1"},
        )
        assert replay.json()["meta"]["tidalStatus"] == "replayed"

        deleted = await api.delete("/scim/v2/Users/u1", headers=HEADERS)
        assert deleted.status_code == 204
        after = await api.get("/scim/v2/Users/u1", headers=HEADERS)
        assert after.status_code == 200
        assert after.json()["active"] is False


async def test_scim_rate_limit_and_service_token_required() -> None:
    from services.apiserver.auth.jwt import issue_token

    clock = FixedClock()
    settings = make_settings(scim_rate_limit_rpm=2)
    app = create_app(settings, memory_bundle(clock=clock.now))
    await _seed_unit(app)
    service_token, _ = issue_token(
        settings,
        uid="svc-idp",
        tenant_id="platform",
        role="platform-admin",
        now=clock.now(),
        service="idp-sync",
    )
    employee_token, _ = issue_token(
        settings, uid="u1", tenant_id="t1", role="employee", now=clock.now()
    )
    service_headers = {"Authorization": f"Bearer {service_token}"}

    async with await _client(app) as api:
        first = await api.get("/scim/v2/Users", headers=service_headers)
        second = await api.get("/scim/v2/Users", headers=service_headers)
        third = await api.get("/scim/v2/Users", headers=service_headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 429

        denied = await api.get(
            "/scim/v2/Users",
            headers={"Authorization": f"Bearer {employee_token}"},
        )
        assert denied.status_code == 403


async def test_tenant_api_accepts_org_unit_kind() -> None:
    clock = FixedClock()
    app = _app(clock)
    admin = Principal(uid="admin", tenant_id="t1", role="platform-admin")
    from services.apiserver.auth.deps import get_current_user

    app.dependency_overrides[get_current_user] = lambda: admin

    async with await _client(app) as api:
        created = await api.post(
            "/api/v1/tenants",
            json={
                "owner_uid": "bu-auto",
                "display_name": "Auto BU",
                "kind": "org_unit",
                "org_unit_id": "bu-auto",
                "bu": "auto",
            },
            headers={"Authorization": "Bearer admin"},
        )
        assert created.status_code == 201, created.text
        data = created.json()["data"]
        assert data["kind"] == "org_unit"
        assert data["namespace"].startswith("tidal-ou-bu-auto-")
        assert data["org_unit_id"] == "bu-auto"
        assert data["bu"] == "auto"