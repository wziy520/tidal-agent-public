"""T-05: OIDC authorization-code + PKCE flow with a fake IdP."""

from __future__ import annotations

import base64
import hashlib
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FIXED_NOW, make_settings

ISSUER = "https://idp.example.com"
CLIENT_ID = "tidal-client"
REDIRECT = "http://localhost:8000/api/v1/auth/callback"


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_keypair(kid: str):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    numbers = key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64(numbers.n),
        "e": _b64(numbers.e),
    }
    return pem, jwk


def oidc_settings(**overrides):
    values = {
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": "s3cret",
        "oidc_authorization_endpoint": f"{ISSUER}/authorize",
        "oidc_token_endpoint": f"{ISSUER}/token",
        "oidc_jwks_uri": f"{ISSUER}/jwks",
        "oidc_redirect_uri": REDIRECT,
    }
    values.update(overrides)
    return make_settings(**values)


class FakeIdP:
    def __init__(self, private_pem, jwk) -> None:
        self.private_pem = private_pem
        self.jwk = jwk
        self.id_token: str | None = None
        self.token_requests: list[str] = []
        self.token_status = 200

    def sign(self, nonce: str, **overrides) -> None:
        now = int(FIXED_NOW.timestamp())
        claims = {
            "iss": overrides.get("iss", ISSUER),
            "aud": overrides.get("aud", CLIENT_ID),
            "sub": overrides.get("sub", "oidc-user"),
            "iat": now,
            "exp": now + overrides.get("exp_offset", 300),
            "nonce": nonce,
        }
        if "groups" in overrides:
            claims["groups"] = overrides["groups"]
        self.id_token = jwt.encode(
            claims,
            self.private_pem,
            algorithm="RS256",
            headers={"kid": self.jwk["kid"]},
        )

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            self.token_requests.append(request.content.decode())
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "nope"})
            return httpx.Response(200, json={"id_token": self.id_token})
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [self.jwk]})
        return httpx.Response(404)


@asynccontextmanager
async def oidc_client(clock, settings, idp):
    idp_http = httpx.AsyncClient(transport=httpx.MockTransport(idp.handler))
    bundle = memory_bundle(clock=clock.now, http=idp_http)
    app = create_app(settings, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        yield bundle, app, client
    await idp_http.aclose()


async def start_login(client, redirect_to: str = "http://localhost:5173/"):
    response = await client.get(
        "/api/v1/auth/login", params={"redirect_to": redirect_to}
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{ISSUER}/authorize?")
    query = parse_qs(urlsplit(location).query)
    return {key: values[0] for key, values in query.items()}


async def test_full_login_sets_cookie_and_provisions(client, clock, bundle):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (bundle, app, client):
        params = await start_login(client)
        assert params["code_challenge_method"] == "S256"
        idp.sign(params["nonce"], groups=["tidal-tenant-admin"])
        callback = await client.get(
            "/api/v1/auth/callback",
            params={"code": "auth-code", "state": params["state"]},
        )
        assert callback.status_code == 302
        assert callback.headers["location"] == "http://localhost:5173/"
        cookie = callback.headers["set-cookie"].lower()
        assert "tidal_session=" in cookie and "httponly" in cookie
        verifier = parse_qs(idp.token_requests[0])["code_verifier"][0]
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()
        assert challenge == params["code_challenge"]
        me = await client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["data"]["uid"] == "oidc-user"
        assert me.json()["data"]["role"] == "tenant-admin"
        owned = await bundle.tenants.by_owner("oidc-user")
        assert owned[0].namespace == "tidal-u-oidc-user"
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.login" in [entry.action for entry in entries]


async def test_state_is_one_time(clock):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (_bundle, _app, client):
        params = await start_login(client)
        idp.sign(params["nonce"])
        first = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert first.status_code == 302
        second = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert second.status_code == 401
        assert second.json()["error"]["code"] == "TOKEN_INVALID"


async def test_nonce_mismatch_rejected(clock):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (bundle, _app, client):
        params = await start_login(client)
        idp.sign("wrong-nonce")
        response = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 401
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.login_failed" in [entry.action for entry in entries]


async def test_wrong_issuer_rejected(clock):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (_bundle, _app, client):
        params = await start_login(client)
        idp.sign(params["nonce"], iss="https://evil.example.com")
        response = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 401


async def test_jwks_key_rotation_refetches(clock):
    settings = oidc_settings()
    old_pem, old_jwk = make_keypair("old")
    pem, jwk = make_keypair("new")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (bundle, _app, client):
        await bundle.cache.set_json("oidc:jwks", {"keys": [old_jwk]})
        params = await start_login(client)
        idp.sign(params["nonce"])
        response = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 302
        assert old_pem


async def test_idp_failure_maps_502(clock):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (bundle, _app, client):
        params = await start_login(client)
        idp.token_status = 500
        response = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "UPSTREAM_ERROR"
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "auth.login_failed" in [entry.action for entry in entries]


async def test_redirect_whitelist(clock):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (_bundle, _app, client):
        response = await client.get(
            "/api/v1/auth/login",
            params={"redirect_to": "https://evil.example.com/phish"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_redirect_with_backslash_is_rejected(clock):
    """Browsers fold `\\` into `/`, so `/\\evil.example.com` is an open redirect."""

    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (_bundle, _app, client):
        for target in ("/\\evil.example.com", "/%5Cevil.example.com"):
            response = await client.get(
                "/api/v1/auth/login", params={"redirect_to": target}
            )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_oidc_not_configured(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        response = await client.get("/api/v1/auth/login")
    assert response.status_code == 404


@pytest.mark.parametrize("groups", [None, ["unknown-group"]])
async def test_role_defaults_to_employee(clock, groups):
    settings = oidc_settings()
    pem, jwk = make_keypair("k1")
    idp = FakeIdP(pem, jwk)
    async with oidc_client(clock, settings, idp) as (_bundle, _app, client):
        params = await start_login(client)
        idp.sign(params["nonce"], groups=groups) if groups else idp.sign(params["nonce"])
        callback = await client.get(
            "/api/v1/auth/callback",
            params={"code": "c", "state": params["state"]},
        )
        assert callback.status_code == 302
        me = await client.get("/api/v1/auth/me")
        assert me.json()["data"]["role"] == "employee"