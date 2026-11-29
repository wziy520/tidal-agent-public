"""Credential leases must be owner/host/scope bound and tenant-admin scoped."""

from __future__ import annotations

import base64

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.adapters.vault_crypto import MemoryJitTokenRegistry
from tidal.errors import ForbiddenError

KEY = base64.b64encode(b"\x33" * 32).decode()
SECRET = "ghp_lease-secret"
GIT_SCOPE = {"repo": "org/repo", "branch": "feature/*"}
SETTINGS = make_settings(
    credential_allowed_hosts=["git.example.com"],
    credential_require_allowlist=True,
    vault_master_key_ref=KEY,
    vault_platform_admins=["root"],
)


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def _world(clock):
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "emp1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1", task_id="task-lease")
    app = create_app(SETTINGS, bundle)
    async with _client(app) as client:
        registered = await client.post(
            "/api/v1/credentials",
            json={
                "purpose": "git_push",
                "host": "git.example.com",
                "scope": dict(GIT_SCOPE),
                "secret": SECRET,
                "ttl_s": 3600,
            },
            headers=auth("emp1", "t1"),
        )
    assert registered.status_code == 201, registered.text
    return app, bundle, task, registered.json()["data"]["id"]


async def test_unknown_credential_id_is_rejected(clock):
    app, _bundle, task, _cred = await _world(clock)
    with pytest.raises(ForbiddenError):
        await app.state.lease_service.issue(
            "missing-credential", task_id=task.id, owner_uid="emp1", ttl_s=600
        )


async def test_cross_owner_credential_is_rejected(clock):
    app, _bundle, task, cred = await _world(clock)
    with pytest.raises(ForbiddenError):
        await app.state.lease_service.issue(
            cred, task_id=task.id, owner_uid="someone-else", ttl_s=600
        )


async def test_host_and_scope_must_match_the_credential(clock):
    app, _bundle, task, cred = await _world(clock)
    with pytest.raises(ForbiddenError):
        await app.state.lease_service.issue(
            cred,
            task_id=task.id,
            owner_uid="emp1",
            ttl_s=600,
            host="evil.example.com",
        )
    with pytest.raises(ForbiddenError):
        await app.state.lease_service.issue(
            cred,
            task_id=task.id,
            owner_uid="emp1",
            ttl_s=600,
            scope={"repo": "other/repo", "branch": "feature/x"},
        )


async def test_matching_credential_issues_a_lease(clock):
    app, _bundle, task, cred = await _world(clock)
    lease = await app.state.lease_service.issue(
        cred, task_id=task.id, owner_uid="emp1", ttl_s=600
    )
    assert lease.credential_id == cred
    assert lease.host == "git.example.com"


async def test_injected_jit_registry_is_wired_into_the_vault(clock):
    registry = MemoryJitTokenRegistry()
    app = create_app(
        SETTINGS, memory_bundle(clock=clock.now), jit_token_registry=registry
    )
    # Production passes a Redis-backed registry so a restart cannot orphan
    # revocable JIT tokens; dev keeps the in-memory one.
    assert app.state.vault is not None
    assert app.state.vault._jit_registry is registry  # noqa: SLF001 - wiring check


async def test_tenant_admin_cannot_administer_another_users_lease(clock):
    app, _bundle, task, cred = await _world(clock)
    lease = await app.state.lease_service.issue(
        cred, task_id=task.id, owner_uid="emp1", ttl_s=600
    )
    async with _client(app) as client:
        listed = await client.get(
            f"/api/v1/credentials/{cred}/leases",
            headers=auth("admin1", "t1", "tenant-admin"),
        )
        assert listed.status_code == 200
        assert listed.json()["data"] == []
        renewed = await client.post(
            f"/api/v1/credentials/{cred}/leases/{lease.lease_id}/renew",
            headers=auth("admin1", "t1", "tenant-admin"),
        )
        assert renewed.status_code == 403
        as_platform = await client.post(
            "/api/v1/credentials/leases/revoke-prefix",
            json={"owner_uid": "emp1", "reason": "leak"},
            headers=auth("root", "platform", "platform-admin"),
        )
        assert as_platform.status_code == 200
        assert as_platform.json()["data"]["revoked"] == 1