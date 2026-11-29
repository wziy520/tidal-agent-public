"""RS256/JWKS interface while HS256 stays the development default."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm

from services.apiserver.app import create_app
from services.apiserver.auth.jwks import (
    HttpJwksProvider,
    StaticJwksProvider,
    decode_rs256_token,
)
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.settings import APISettings
from tests.conftest import FIXED_NOW
from tidal.errors import AuthError

ISSUER = "https://idp.example.com/realms/tidal"
AUDIENCE = "tidal"
KID = "kid-2026-11"


def _keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})
    return private_key, jwk


def _claims(**overrides):
    now = FIXED_NOW
    claims = {
        "sub": "u1",
        "tidal:tenant": "tenant-1",
        "tidal:role": "employee",
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=1)).timestamp()),
    }
    claims.update(overrides)
    return claims


@pytest.fixture(scope="module")
def keypair():
    return _keypair()


def _token(private_key, **overrides) -> str:
    return jwt.encode(
        _claims(**overrides), private_key, algorithm="RS256", headers={"kid": KID}
    )


def _settings(**overrides) -> APISettings:
    values = {
        "dev_auth": False,
        "dev_auth_secret": "",
        "oidc_jwks_uri": "https://idp.example.com/jwks",
        "oidc_issuer": ISSUER,
        "jwt_audience": AUDIENCE,
    }
    values.update(overrides)
    return APISettings(**values)


async def test_static_provider_verifies_rs256(keypair) -> None:
    private_key, jwk = keypair
    principal = await decode_rs256_token(
        _token(private_key),
        StaticJwksProvider([jwk]),
        issuer=ISSUER,
        audience=AUDIENCE,
        now=FIXED_NOW,
    )
    assert principal.uid == "u1"
    assert principal.tenant_id == "tenant-1"
    assert principal.role == "employee"


async def test_wrong_audience_is_rejected(keypair) -> None:
    private_key, jwk = keypair
    with pytest.raises(AuthError):
        await decode_rs256_token(
            _token(private_key),
            StaticJwksProvider([jwk]),
            issuer=ISSUER,
            audience="another-service",
            now=FIXED_NOW,
        )


async def test_expired_token_is_rejected_by_injected_clock(keypair) -> None:
    private_key, jwk = keypair
    expired = _claims(exp=int(FIXED_NOW.timestamp()) - 3600)
    token = jwt.encode(
        expired, private_key, algorithm="RS256", headers={"kid": KID}
    )
    with pytest.raises(AuthError):
        await decode_rs256_token(
            token,
            StaticJwksProvider([jwk]),
            issuer=ISSUER,
            audience=AUDIENCE,
            now=FIXED_NOW,
        )


async def test_http_jwks_provider_fetches_and_caches(keypair) -> None:
    _private_key, jwk = keypair
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert str(request.url) == "https://idp.example.com/jwks"
        return httpx.Response(200, json={"keys": [jwk]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        provider = HttpJwksProvider(
            "https://idp.example.com/jwks", http=http
        )
        token = _token(keypair[0])
        first = await provider.signing_key(token)
        second = await provider.signing_key(token)
    assert first is not None and second is not None
    assert requests == 1


async def test_apiserver_uses_jwks_provider_for_rs256(keypair) -> None:
    private_key, jwk = keypair
    settings = _settings()
    app = create_app(
        settings, memory_bundle(clock=lambda: FIXED_NOW)
    )
    app.state.jwks_provider = StaticJwksProvider([jwk])
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {_token(private_key)}"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["uid"] == "u1"