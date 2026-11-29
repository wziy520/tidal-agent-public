"""E3-T2/T3: virtual keys, model whitelist and alias-bypass defences (RED)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.main import create_app
from services.modelgateway.virtual_keys import (
    ModelAdminService,
    VirtualKeyRegistry,
    VirtualKeyTier,
)
from tidal.adapters.memory import MemoryAuditRepo
from tidal.errors import ForbiddenError, ValidationError

from .conftest import (
    AUDIENCE,
    SECRET,
    FirstChoiceRng,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

OK_BODY = {
    "id": "chatcmpl-vk",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _app(handler, *, aliases=None, redis=None, settings=None, audit=None):
    from tidal.adapters.memory import MemoryUsageRepo

    return create_app(
        settings or service_settings(),
        endpoint_set=endpoint_set(
            endpoint("ep-a", models=["m1"]),
            endpoint("ep-b", models=["m2"]),
            aliases=aliases,
        ),
        usage_repo=MemoryUsageRepo(),
        redis=redis,
        transport=httpx.MockTransport(handler),
        rng=FirstChoiceRng(),
        audit=audit,
    )


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
    )


# --- virtual key model ----------------------------------------------------


async def test_virtual_key_hierarchy_caps_and_cascade_revoke():
    clock = Clock()
    registry = VirtualKeyRegistry(clock=clock, max_task_ttl_s=600)
    root = await registry.issue_root(
        owner_uid="ops",
        allowed_models=frozenset({"m1", "m2"}),
        ttl_s=3600,
    )
    tenant = await registry.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="tenant-admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=1200,
        budget=100,
        rpm=60,
        tpm=10_000,
    )
    task = await registry.issue_task(
        parent_token=tenant.token,
        task_id="task-1",
        owner_uid="u-1",
        ttl_s=10_000,
        budget=50,
    )

    assert tenant.key.tier is VirtualKeyTier.TENANT
    assert task.key.tier is VirtualKeyTier.TASK
    assert task.key.allowed_models == frozenset({"m1"})
    assert task.key.budget == 50
    assert task.key.expires_at == NOW.replace(minute=10)  # capped at 600s
    assert registry.resolve(task.token).key_id == task.key.key_id
    assert registry.resolve("bogus") is None

    with pytest.raises(ValidationError):
        await registry.issue_tenant(
            parent_token=root.token,
            tenant_id="tenant-2",
            owner_uid="x",
            allowed_models=frozenset({"m3"}),
            ttl_s=60,
        )
    with pytest.raises(ValidationError):
        await registry.issue_task(
            parent_token=tenant.token,
            task_id="task-2",
            owner_uid="u-1",
            ttl_s=60,
            budget=101,
        )
    with pytest.raises(ForbiddenError):
        await registry.issue_task(
            parent_token=root.token,
            task_id="task-3",
            owner_uid="u-1",
            ttl_s=60,
        )

    await registry.revoke(tenant.key.key_id, actor="tenant-admin")
    assert registry.get(task.key.key_id).revoked_at is not None
    assert registry.get(task.key.key_id).is_active(clock()) is False


async def test_virtual_key_token_never_embeds_upstream_secret():
    registry = VirtualKeyRegistry(clock=Clock())
    issued = await registry.issue_root(owner_uid="ops", ttl_s=60)
    assert issued.token not in issued.key.model_dump_json()
    assert "sk-" not in issued.token
    assert "api_key" not in issued.key.model_dump()


async def test_task_key_binding_requires_task_and_owner():
    clock = Clock()
    registry = VirtualKeyRegistry(clock=clock)
    root = await registry.issue_root(owner_uid="ops", ttl_s=60)
    tenant = await registry.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=60,
    )
    with pytest.raises(ValidationError):
        await registry.issue_task(
            parent_token=tenant.token,
            task_id="",
            owner_uid="u-1",
            ttl_s=10,
        )


# --- token claims ---------------------------------------------------------


def test_principal_parses_virtual_key_claims():
    token = make_token(
        key_id="key-1",
        models=["m1", "m2"],
        budget_scope="task",
        rpm=30,
        tpm=1000,
        model_budgets={"m1": 500},
    )
    principal = principal_from_token(
        token, key_provider=HmacKeyProvider(SECRET), audience=AUDIENCE
    )
    assert principal.key_id == "key-1"
    assert principal.allowed_models == frozenset({"m1", "m2"})
    assert principal.budget_scope == "task"
    assert principal.rpm == 30
    assert principal.tpm == 1000
    assert principal.model_budgets == {"m1": 500}


# --- gateway whitelist ----------------------------------------------------


@pytest.mark.asyncio
async def test_key_model_whitelist_denies_other_models_without_upstream_call():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    app = _app(handler)
    token = make_token(key_id="key-1", models=["m1"])
    async with _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m2", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"
    assert calls == 0


@pytest.mark.asyncio
async def test_alias_is_resolved_before_whitelist_and_budget():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    app = _app(handler, aliases={"fast": "m1"})
    token = make_token(key_id="key-1", models=["m1"])
    async with _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    assert response.headers["x-tidal-model"] == "m1"
    assert calls == 1


@pytest.mark.asyncio
async def test_alias_cannot_bypass_per_model_budget(redis):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    await redis.set("mgw:budget:model:tenant-1:task-1:m1", "10")
    settings = service_settings(model_token_budgets={"m1": 10})
    app = _app(handler, aliases={"fast": "m1"}, redis=redis, settings=settings)
    token = make_token(key_id="key-1", models=["m1"], task="task-1", model_budgets={"m1": 10})
    async with _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "model_budget_exceeded"
    assert calls == 0


@pytest.mark.asyncio
async def test_models_listing_is_filtered_by_key_whitelist():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("models listing must not call upstream")

    app = _app(handler)
    token = make_token(key_id="key-1", models=["m2"])
    async with _client(app) as client:
        response = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == ["m2"]


# --- request-level bypass attempts ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["deployment", "upstream", "api_base"])
async def test_request_cannot_select_deployment_or_upstream(field):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    app = _app(handler)
    token = make_token()
    async with _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "m1",
                "messages": [{"role": "user", "content": "hi"}],
                field: "ep-b",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert calls == 0


@pytest.mark.asyncio
async def test_unknown_alias_is_400_but_unknown_model_stays_404():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    app = _app(handler, aliases={"broken": "missing-model"})
    token = make_token()
    async with _client(app) as client:
        alias = await client.post(
            "/v1/chat/completions",
            json={"model": "broken", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        unknown = await client.post(
            "/v1/chat/completions",
            json={"model": "nope", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert alias.status_code == 400
    assert alias.json()["error"]["code"] == "alias_unresolved"
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "model_not_found"


# --- model management -----------------------------------------------------


async def test_model_catalog_changes_require_admin_and_are_audited():
    audit = MemoryAuditRepo()
    admin = ModelAdminService(
        endpoint_set(
            endpoint("ep-a", models=["m1"]),
            endpoint("ep-b", models=["m2"]),
        ),
        audit=audit,
        clock=Clock(),
    )
    with pytest.raises(ForbiddenError):
        await admin.update(
            actor_uid="u-1", roles={"employee"}, model_aliases={"fast": "m1"}
        )
    updated = await admin.update(
        actor_uid="admin", roles={"platform-admin"}, model_aliases={"fast": "m1"}
    )
    assert updated.model_aliases == {"fast": "m1"}
    assert admin.catalog_version == 1
    entries, _ = await audit.query(None, 1, 100)
    assert entries[0].action == "model.catalog_updated"
    assert entries[0].payload["model_aliases"] == {"fast": "m1"}

    with pytest.raises(ValidationError):
        await admin.update(
            actor_uid="admin",
            roles={"platform-admin"},
            model_aliases={"fast": "missing-model"},
        )

@pytest.mark.asyncio
async def test_model_and_budget_denials_write_decision_audit(redis):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    audit = MemoryAuditRepo()
    app = _app(handler, audit=audit)
    token = make_token(key_id="key-1", models=["m2"])
    async with _client(app) as client:
        await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    entries, _ = await audit.query(None, 1, 100)
    assert entries[0].action == "model.denied"
    assert entries[0].payload["model"] == "m1"

    await redis.set("mgw:budget:model:tenant-1:task-1:m1", "10")
    budget_app = _app(
        handler, redis=redis, settings=service_settings(model_token_budgets={"m1": 10}),
        audit=audit,
    )
    budget_token = make_token(task="task-1", model_budgets={"m1": 10})
    async with _client(budget_app) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {budget_token}"},
        )
    assert response.status_code == 429
    assert calls == 0
    entries, _ = await audit.query(None, 1, 100)
    assert entries[0].action == "budget.denied"
    assert entries[0].payload["code"] == "model_budget_exceeded"
