"""JWKS verification must survive key rotation and cache TTL expiry."""

from __future__ import annotations

import base64

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from services.apiserver.auth.jwks import HttpJwksProvider
from services.apiserver.repository.memory import MemoryCache

JWKS_URL = "https://idp.example.com/jwks"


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


def token_for(pem: bytes, kid: str) -> str:
    return jwt.encode({"sub": "u"}, pem, algorithm="RS256", headers={"kid": kid})


class FakeJwks:
    def __init__(self, jwk: dict) -> None:
        self.jwk = jwk
        self.calls = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(200, json={"keys": [self.jwk]})


async def test_rotated_key_inside_ttl_triggers_one_refetch(clock):
    pem_old, jwk_old = make_keypair("old")
    pem_new, jwk_new = make_keypair("new")
    server = FakeJwks(jwk_old)
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    provider = HttpJwksProvider(JWKS_URL, http=http, clock=clock.now, ttl_s=300)
    try:
        await provider.signing_key(token_for(pem_old, "old"))
        assert server.calls == 1
        # Same kid within TTL: no network.
        await provider.signing_key(token_for(pem_old, "old"))
        assert server.calls == 1
        # The IdP rotated: unknown kid must refetch instead of failing auth.
        server.jwk = jwk_new
        await provider.signing_key(token_for(pem_new, "new"))
        assert server.calls == 2
    finally:
        await http.aclose()


async def test_in_process_document_expires_with_ttl(clock):
    pem, jwk = make_keypair("k1")
    server = FakeJwks(jwk)
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    provider = HttpJwksProvider(JWKS_URL, http=http, clock=clock.now, ttl_s=30)
    try:
        await provider.signing_key(token_for(pem, "k1"))
        assert server.calls == 1
        clock.advance(seconds=31)
        await provider.signing_key(token_for(pem, "k1"))
        assert server.calls == 2
    finally:
        await http.aclose()


async def test_stale_cached_document_is_refreshed_on_unknown_kid(clock):
    pem_old, jwk_old = make_keypair("old")
    pem_new, jwk_new = make_keypair("new")
    server = FakeJwks(jwk_new)
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    cache = MemoryCache()
    await cache.set_json(f"oidc:jwks:{JWKS_URL}", {"keys": [jwk_old]}, ttl_s=3600)
    provider = HttpJwksProvider(
        JWKS_URL, http=http, cache=cache, clock=clock.now, ttl_s=300
    )
    try:
        await provider.signing_key(token_for(pem_new, "new"))
        assert server.calls == 1
        refreshed = await cache.get_json(f"oidc:jwks:{JWKS_URL}")
        assert refreshed is not None
        assert refreshed["keys"][0]["kid"] == "new"
    finally:
        await http.aclose()