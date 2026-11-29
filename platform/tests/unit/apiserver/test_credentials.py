"""Credential vault API: host allowlist, metadata-only responses, owner checks."""

from __future__ import annotations

import base64

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, headers_for, make_settings

KEY = base64.b64encode(b"\x11" * 32).decode()
SECRET = "ghp_top-secret-value"
SETTINGS = make_settings(
    credential_allowed_hosts=["git.example.com", ".corp.example.com"],
    credential_owner_hosts={"emp1": ["dept.git.example.net"]},
    credential_require_allowlist=True,
    vault_master_key_ref=KEY,
    vault_platform_admins=["root"],
)
GIT_SCOPE = {"repo": "org/repo", "branch": "feature/*"}


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


@pytest.fixture
def app(clock):
    return create_app(SETTINGS, memory_bundle(clock=clock.now))


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as http_client:
        yield http_client


@pytest.fixture
def bundle(app):
    return app.state.repos


def payload(**overrides) -> dict:
    data = {
        "purpose": "git_push",
        "host": "git.example.com",
        "scope": dict(GIT_SCOPE),
        "secret": SECRET,
        "ttl_s": 3600,
    }
    data.update(overrides)
    return data


async def register(client, headers=None, **overrides):
    return await client.post(
        "/api/v1/credentials",
        json=payload(**overrides),
        headers=headers or auth("emp1", "t1"),
    )


async def test_register_returns_metadata_only(client, bundle):
    response = await register(client)
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["owner_uid"] == "emp1"
    assert data["purpose"] == "git_push"
    assert data["host"] == "git.example.com"
    assert data["status"] == "active"
    assert "ciphertext" not in data and "dek_wrapped" not in data
    assert SECRET not in response.text
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "credential.register" in [entry.action for entry in entries]
    stored_chain = repr(entries)
    assert SECRET not in stored_chain


async def test_register_rejects_unlisted_host(client):
    response = await register(client, host="evil.example.org")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_register_rejects_host_with_scheme(client):
    response = await register(client, host="https://git.example.com")
    assert response.status_code == 400


async def test_department_host_is_owner_scoped(client):
    ok = await register(client, host="dept.git.example.net")
    assert ok.status_code == 201
    denied = await register(
        client, headers=auth("emp2", "t2"), host="dept.git.example.net"
    )
    assert denied.status_code == 400


async def test_register_requires_scope_for_purpose(client):
    response = await register(client, scope={"repo": "org/repo"})
    assert response.status_code == 400


async def test_register_rejects_oversized_secret(client):
    response = await register(client, secret="x" * 70_000)
    assert response.status_code == 400


async def test_register_rejects_excessive_ttl(client):
    response = await register(client, ttl_s=10**9)
    assert response.status_code == 400


async def test_list_is_owner_scoped(client):
    await register(client)
    await register(client, headers=auth("emp2", "t2"))
    own = await client.get("/api/v1/credentials", headers=auth("emp1", "t1"))
    assert own.status_code == 200
    assert [row["owner_uid"] for row in own.json()["data"]] == ["emp1"]
    other = await client.get("/api/v1/credentials", headers=auth("emp2", "t2"))
    assert [row["owner_uid"] for row in other.json()["data"]] == ["emp2"]
    assert SECRET not in own.text


async def test_owner_revocation(client):
    created = (await register(client)).json()["data"]
    response = await client.delete(
        f"/api/v1/credentials/{created['id']}", headers=auth("emp1", "t1")
    )
    assert response.status_code == 200
    assert response.json()["data"] == {"id": created["id"], "status": "revoked"}
    listed = await client.get("/api/v1/credentials", headers=auth("emp1", "t1"))
    assert listed.json()["data"][0]["status"] == "revoked"


async def test_non_owner_revocation_is_forbidden_and_audited(client, bundle):
    created = (await register(client)).json()["data"]
    response = await client.delete(
        f"/api/v1/credentials/{created['id']}", headers=auth("emp2", "t2")
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    listed = await client.get("/api/v1/credentials", headers=auth("emp1", "t1"))
    assert listed.json()["data"][0]["status"] == "active"
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "credential.denied" in [entry.action for entry in entries]
    assert SECRET not in repr(entries)


async def test_platform_admin_revocation(client):
    created = (await register(client)).json()["data"]
    response = await client.delete(
        f"/api/v1/credentials/{created['id']}",
        headers=auth("root", "platform", "platform-admin"),
    )
    assert response.status_code == 200


async def test_unknown_credential_is_404(client):
    response = await client.delete(
        "/api/v1/credentials/missing", headers=auth("emp1", "t1")
    )
    assert response.status_code == 404


async def test_auditor_cannot_register(client):
    response = await register(client, headers=auth("aud", "t1", "auditor"))
    assert response.status_code == 403


async def test_vault_unconfigured_returns_502(clock):
    settings = make_settings()
    app = create_app(settings, memory_bundle(clock=clock.now))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/v1/credentials",
            json=payload(),
            headers=headers_for(settings, FixedClock(), "emp1", "t1"),
        )
    assert response.status_code == 502