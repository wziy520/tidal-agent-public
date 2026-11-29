"""MCP-T07: server-side credential injection and zero-credential boundary (RED)."""

from __future__ import annotations

import base64
import os
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.exceptions import InvalidTag

from services.mcpgateway.credentials import (
    CachingCredentialBroker,
    PGEncryptedBroker,
    StaticCredentialBroker,
    UpstreamCredential,
    credential_headers,
    decrypt_secret,
    encrypt_secret,
)
from services.mcpgateway.errors import CredentialUnavailable
from services.mcpgateway.repo import MemoryCredentialRepo
from services.mcpgateway.schemas import EncryptedCredential

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _credential(headers: dict[str, str], expires_in: int = 600) -> UpstreamCredential:
    return UpstreamCredential(
        headers=headers,
        expires_at=NOW + timedelta(seconds=expires_in),
        lease_id="lease-1",
    )


def test_credential_headers_mapping():
    assert credential_headers("api_key", "secret") == {"X-API-Key": "secret"}
    assert credential_headers("bearer", "secret") == {"Authorization": "Bearer secret"}
    assert credential_headers("none", "secret") == {}


@pytest.mark.asyncio
async def test_static_broker_isolates_by_tenant():
    broker = StaticCredentialBroker(
        {
            ("tenant-a", "github"): _credential({"X-API-Key": "token-a"}),
            ("tenant-b", "github"): _credential({"X-API-Key": "token-b"}),
        }
    )
    a = await broker.fetch("tenant-a", "github", "api_key", "ref")
    b = await broker.fetch("tenant-b", "github", "api_key", "ref")
    assert a.headers["X-API-Key"] == "token-a"
    assert b.headers["X-API-Key"] == "token-b"
    with pytest.raises(CredentialUnavailable):
        await broker.fetch("tenant-c", "github", "api_key", "ref")


@pytest.mark.asyncio
async def test_caching_broker_uses_unexpired_cache_when_broker_drops():
    class FlakyBroker:
        def __init__(self) -> None:
            self.down = False

        async def fetch(self, tenant_id, server_name, auth_type, auth_ref):  # noqa: ARG002
            if self.down:
                raise RuntimeError("vault down")
            return _credential({"X-API-Key": "cached"})

    now = [NOW]
    inner = FlakyBroker()
    broker = CachingCredentialBroker(inner, clock=lambda: now[0])
    await broker.fetch("tenant-a", "github", "api_key", "ref")
    inner.down = True
    cached = await broker.fetch("tenant-a", "github", "api_key", "ref")
    assert cached.headers["X-API-Key"] == "cached"

    now[0] = NOW + timedelta(seconds=601)
    with pytest.raises(CredentialUnavailable):
        await broker.fetch("tenant-a", "github", "api_key", "ref")


@pytest.mark.asyncio
async def test_cache_is_scoped_per_tenant():
    calls: list[str] = []

    class CountingBroker:
        async def fetch(self, tenant_id, server_name, auth_type, auth_ref):  # noqa: ARG002
            calls.append(tenant_id)
            return _credential({"X-API-Key": tenant_id})

    broker = CachingCredentialBroker(CountingBroker(), clock=lambda: NOW)
    a = await broker.fetch("tenant-a", "github", "api_key", "ref")
    b = await broker.fetch("tenant-b", "github", "api_key", "ref")
    assert a.headers["X-API-Key"] == "tenant-a"
    assert b.headers["X-API-Key"] == "tenant-b"
    assert calls == ["tenant-a", "tenant-b"]


def test_encrypt_decrypt_roundtrip_and_aad_binding():
    key = _key()
    ciphertext, nonce = encrypt_secret(key, b"top-secret", aad=b"tenant-a|github")
    assert ciphertext != b"top-secret"
    assert len(nonce) == 12
    assert decrypt_secret(key, ciphertext, nonce, aad=b"tenant-a|github") == b"top-secret"
    with pytest.raises(InvalidTag):
        decrypt_secret(key, ciphertext, nonce, aad=b"tenant-b|github")


@pytest.mark.asyncio
async def test_pg_encrypted_broker_fetches_tenant_secret():
    key = _key()
    repo = MemoryCredentialRepo()
    ciphertext, nonce = encrypt_secret(key, b"token-123", aad=b"tenant-a|github")
    await repo.put(
        EncryptedCredential(
            tenant_id="tenant-a",
            server_name="github",
            ciphertext=ciphertext,
            nonce=nonce,
            updated_at=NOW,
        )
    )
    broker = PGEncryptedBroker(repo, key, clock=lambda: NOW)
    credential = await broker.fetch("tenant-a", "github", "api_key", "ignored")
    assert credential.headers == {"X-API-Key": "token-123"}
    assert credential.expires_at > NOW

    with pytest.raises(CredentialUnavailable):
        await broker.fetch("tenant-b", "github", "api_key", "ignored")