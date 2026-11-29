"""SCIM 2.0 Groups plus cross-replica idempotency and rate limiting."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fakeredis import aioredis
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.deps import require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, make_settings
from tidal.adapters.scim import MemoryScimGroupStore
from tidal.org import Membership, OrgKind, OrgUnit

SERVICE = Principal(
    uid="svc-idp", tenant_id="platform", role="platform-admin", service="idp-sync"
)
HEADERS = {"Authorization": "Bearer service-token"}


def _app(clock: FixedClock, *, redis=None, **settings_overrides):
    settings = make_settings(**settings_overrides)
    app = create_app(settings, memory_bundle(clock=clock.now))
    app.dependency_overrides[require_service] = lambda: SERVICE
    if redis is not None:
        app.state.redis = redis
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def _seed(app, clock: FixedClock, uids=("u1", "u2", "u3")) -> None:
    await app.state.org_directory.save(
        OrgUnit(id="bu-auto", kind=OrgKind.BU, name="auto", path="bu-auto")
    )
    for uid in uids:
        await app.state.org_directory.save_membership(
            Membership(
                uid=uid,
                org_unit_id="bu-auto",
                title="Engineer",
                valid_from=clock.now(),
            )
        )


async def test_group_lifecycle_and_member_sync() -> None:
    clock = FixedClock()
    app = _app(clock)
    await _seed(app, clock)
    async with _client(app) as api:
        created = await api.post(
            "/scim/v2/Groups",
            headers=HEADERS,
            json={
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                "displayName": "platform-oncall",
                "externalId": "grp-1",
                "members": [{"value": "u1"}, {"value": "u2"}],
            },
        )
        assert created.status_code == 201, created.text
        group = created.json()
        assert group["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:Group"]
        assert group["displayName"] == "platform-oncall"
        assert [member["value"] for member in group["members"]] == ["u1", "u2"]
        group_id = group["id"]

        listed = await api.get(
            "/scim/v2/Groups",
            params={"filter": 'displayName eq "platform-oncall"'},
            headers=HEADERS,
        )
        assert listed.status_code == 200
        assert listed.json()["totalResults"] == 1

        patched = await api.patch(
            f"/scim/v2/Groups/{group_id}",
            headers=HEADERS,
            json={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [
                    {"op": "add", "path": "members", "value": [{"value": "u3"}]},
                    {"op": "remove", "path": "members", "value": [{"value": "u1"}]},
                ],
            },
        )
        assert patched.status_code == 200, patched.text
        assert [item["value"] for item in patched.json()["members"]] == ["u2", "u3"]

        replaced = await api.put(
            f"/scim/v2/Groups/{group_id}",
            headers=HEADERS,
            json={"displayName": "platform-sre", "members": [{"value": "u1"}]},
        )
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["displayName"] == "platform-sre"
        assert [item["value"] for item in replaced.json()["members"]] == ["u1"]

        deleted = await api.delete(f"/scim/v2/Groups/{group_id}", headers=HEADERS)
        assert deleted.status_code == 204
        again = await api.delete(f"/scim/v2/Groups/{group_id}", headers=HEADERS)
        assert again.status_code == 204
        missing = await api.get(f"/scim/v2/Groups/{group_id}", headers=HEADERS)
        assert missing.status_code == 404


async def test_group_rejects_unknown_and_inactive_members() -> None:
    clock = FixedClock()
    app = _app(clock)
    await _seed(app, clock)
    await app.state.org_directory.save_membership(
        Membership(
            uid="u-gone",
            org_unit_id="bu-auto",
            valid_from=clock.now(),
            status="terminated",
        )
    )
    async with _client(app) as api:
        unknown = await api.post(
            "/scim/v2/Groups",
            headers=HEADERS,
            json={"displayName": "bad", "members": [{"value": "nobody"}]},
        )
        assert unknown.status_code == 400
        inactive = await api.post(
            "/scim/v2/Groups",
            headers=HEADERS,
            json={"displayName": "bad-2", "members": [{"value": "u-gone"}]},
        )
        assert inactive.status_code == 400


async def test_groups_are_idempotent_across_replicas() -> None:
    clock = FixedClock()
    redis = aioredis.FakeRedis(decode_responses=True)
    app_a = _app(clock, redis=redis)
    app_b = _app(clock, redis=redis)
    await _seed(app_a, clock)
    await _seed(app_b, clock)
    payload = {
        "displayName": "data-platform",
        "members": [{"value": "u1"}],
    }
    headers = {**HEADERS, "Idempotency-Key": "group-key-1"}

    async with _client(app_a) as api_a, _client(app_b) as api_b:
        created = await api_a.post("/scim/v2/Groups", json=payload, headers=headers)
        assert created.status_code == 201, created.text
        replay = await api_b.post("/scim/v2/Groups", json=payload, headers=headers)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == created.json()["id"]

        visible = await api_b.get(
            "/scim/v2/Groups",
            params={"filter": 'displayName eq "data-platform"'},
            headers=HEADERS,
        )
        assert visible.json()["totalResults"] == 1

        conflict = await api_b.post(
            "/scim/v2/Groups",
            json={**payload, "members": [{"value": "u2"}]},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    groups = await app_a.state.scim_shared.groups.list_all()
    assert len(groups) == 1
    await redis.aclose()


async def test_user_idempotency_across_replicas() -> None:
    clock = FixedClock()
    redis = aioredis.FakeRedis(decode_responses=True)
    settings = {"scim_rate_limit_rpm": 100}
    app_a = _app(clock, redis=redis, **settings)
    app_b = _app(clock, redis=redis, **settings)
    await _seed(app_a, clock)
    await _seed(app_b, clock)
    payload = {
        "userName": "u-new",
        "active": True,
        "title": "Engineer",
        "orgUnitId": "bu-auto",
    }
    headers = {**HEADERS, "Idempotency-Key": "user-key-1"}

    async with _client(app_a) as api_a, _client(app_b) as api_b:
        first = await api_a.post("/scim/v2/Users", json=payload, headers=headers)
        assert first.status_code == 201, first.text
        replay = await api_b.post("/scim/v2/Users", json=payload, headers=headers)
        assert replay.status_code in {200, 201}, replay.text
        membership = await app_b.state.org_directory.by_uid("u-new")
        assert membership is not None and membership.title == "Engineer"

        conflict = await api_b.post(
            "/scim/v2/Users", json={**payload, "title": "Different"}, headers=headers
        )
        assert conflict.status_code == 409
    await redis.aclose()


async def test_rate_limit_is_shared_across_replicas() -> None:
    clock = FixedClock()
    redis = aioredis.FakeRedis(decode_responses=True)
    settings = {"scim_rate_limit_rpm": 2}
    app_a = _app(clock, redis=redis, **settings)
    app_b = _app(clock, redis=redis, **settings)
    async with _client(app_a) as api_a, _client(app_b) as api_b:
        assert (await api_a.get("/scim/v2/Users", headers=HEADERS)).status_code == 200
        assert (await api_b.get("/scim/v2/Users", headers=HEADERS)).status_code == 200
        denied = await api_b.get("/scim/v2/Users", headers=HEADERS)
        assert denied.status_code == 429
    await redis.aclose()


async def test_service_provider_config_advertises_groups() -> None:
    clock = FixedClock()
    app = _app(clock)
    async with _client(app) as api:
        response = await api.get("/scim/v2/ServiceProviderConfig", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["groups"] == {"supported": True}


async def test_repo_bundle_scim_store_takes_precedence_over_redis() -> None:
    """A RepoBundle group store (PG in production) wins over the Redis cache."""

    clock = FixedClock()
    redis = aioredis.FakeRedis(decode_responses=True)
    groups = MemoryScimGroupStore()
    bundle = replace(memory_bundle(clock=clock.now), scim_groups=groups)
    app = create_app(make_settings(scim_rate_limit_rpm=100), bundle)
    app.state.redis = redis
    app.dependency_overrides[require_service] = lambda: SERVICE
    await _seed(app, clock)
    try:
        async with _client(app) as api:
            created = await api.post(
                "/scim/v2/Groups",
                headers=HEADERS,
                json={"displayName": "pg-backed", "members": [{"value": "u1"}]},
            )
            assert created.status_code == 201, created.text
            group_id = created.json()["id"]
            stored = await groups.list_all()
            assert [group.group_id for group in stored] == [group_id]
            # Group documents never land in Redis; only idempotency/rate keys do.
            assert await redis.keys("tidal:scim:group:*") == []
            assert await groups.delete(group_id) is True
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_group_store_protocol_is_async_safe() -> None:
    from tidal.adapters.scim import MemoryScimGroupStore, ScimGroup

    store = MemoryScimGroupStore()
    now = FixedClock().now()
    group = ScimGroup(
        group_id="g1", display_name="x", members=("u1",), created_at=now, updated_at=now
    )
    await store.save(group)
    assert await store.by_display_name("x") == group
    assert await store.delete("g1") is True
    assert await store.get("g1") is None