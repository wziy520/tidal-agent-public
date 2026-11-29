"""T-04: development HMAC JWT issue/verify and auth dependencies."""

from __future__ import annotations

import jwt

from services.apiserver.app import create_app
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    TEST_SECRET,
    code_dev_payload,
    make_settings,
    seed_tenant,
)


def _claims(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


async def test_dev_token_issues_contract_claims(client, bundle):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/auth/dev-token",
        json={"uid": "u1", "tenant_id": "t1", "role": "employee"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["token_type"] == "bearer"
    claims = _claims(data["token"])
    assert claims["sub"] == "u1"
    assert claims["tidal:tenant"] == "t1"
    assert claims["tidal:role"] == "employee"
    assert claims["iss"] == "tidal-apiserver"
    assert "tidal" in claims["aud"]
    assert claims["exp"] - claims["iat"] == data["expires_in"] == 28800


async def test_dev_login_alias(client, bundle):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/auth/dev-login", json={"uid": "u1", "tenant_id": "t1"}
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["access_token"]
    assert data["refresh_token"]
    assert data["user"]["uid"] == "u1"
    assert data["user"]["tenant_id"] == "t1"
    assert data["user"]["display_name"] == "u1"


async def test_dev_token_route_absent_when_disabled(clock):
    settings = make_settings(dev_auth=False, dev_auth_secret="")
    app = create_app(settings)
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post(
            "/api/v1/auth/dev-token", json={"uid": "u1", "role": "employee"}
        )
    assert response.status_code == 404


async def test_me_endpoint(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get("/api/v1/auth/me", headers=auth("u1", "t1"))
    assert response.status_code == 200
    assert response.json()["data"]["uid"] == "u1"
    assert response.json()["data"]["tenant_id"] == "t1"


async def test_expired_token_rejected(client):
    forged = jwt.encode(
        {
            "sub": "u1",
            "tidal:tenant": "t1",
            "tidal:role": "employee",
            "iat": int(FIXED_NOW.timestamp()) - 100,
            "exp": int(FIXED_NOW.timestamp()) - 60,
            "iss": "tidal-apiserver",
            "aud": "tidal",
        },
        TEST_SECRET,
        algorithm="HS256",
    )
    response = await client.get(
        "/api/v1/tasks", headers={"Authorization": f"Bearer {forged}"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_missing_custom_claim_rejected(client):
    forged = jwt.encode(
        {
            "sub": "u1",
            "iat": int(FIXED_NOW.timestamp()),
            "exp": int(FIXED_NOW.timestamp()) + 1000,
            "iss": "tidal-apiserver",
            "aud": "tidal",
        },
        TEST_SECRET,
        algorithm="HS256",
    )
    response = await client.get(
        "/api/v1/tasks", headers={"Authorization": f"Bearer {forged}"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_alg_none_rejected(client):
    forged = jwt.encode(
        {
            "sub": "u1",
            "tidal:tenant": "t1",
            "tidal:role": "employee",
            "iat": int(FIXED_NOW.timestamp()),
            "exp": int(FIXED_NOW.timestamp()) + 1000,
            "iss": "tidal-apiserver",
            "aud": "tidal",
        },
        key="",
        algorithm="none",
    )
    response = await client.get(
        "/api/v1/tasks", headers={"Authorization": f"Bearer {forged}"}
    )
    assert response.status_code == 401


async def test_bearer_cookie_conflict(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    forged = jwt.encode(
        {"sub": "u2", "tidal:tenant": "t1", "tidal:role": "employee",
         "iat": int(FIXED_NOW.timestamp()), "exp": int(FIXED_NOW.timestamp()) + 1000,
         "iss": "tidal-apiserver", "aud": "tidal"},
        TEST_SECRET, algorithm="HS256",
    )
    client.cookies.set("tidal_session", forged)
    response = await client.get("/api/v1/auth/me", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "TOKEN_INVALID"


async def test_cookie_auth_and_csrf(client, bundle):
    await seed_tenant(bundle, "t1", "u1")
    login = await client.post(
        "/api/v1/auth/dev-token", json={"uid": "u1", "tenant_id": "t1"}
    )
    token = login.json()["data"]["token"]
    client.cookies.set("tidal_session", token)
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    without_csrf = await client.post("/api/v1/tasks", json=code_dev_payload())
    assert without_csrf.status_code == 401
    with_csrf = await client.post(
        "/api/v1/tasks",
        json=code_dev_payload(),
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert with_csrf.status_code == 201


async def test_ttl_override(clock):
    from httpx import ASGITransport, AsyncClient

    from services.apiserver.repository.memory import memory_bundle

    settings = make_settings(jwt_ttl_s=60)
    app = create_app(settings, memory_bundle(clock=clock.now))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await seed_tenant(app.state.repos, "t1", "u1")
        response = await client.post(
            "/api/v1/auth/dev-token", json={"uid": "u1", "tenant_id": "t1"}
        )
    assert response.json()["data"]["expires_in"] == 60