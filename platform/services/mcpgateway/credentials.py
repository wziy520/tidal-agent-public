"""Server-side credential brokers.  Credentials never enter the sandbox.

``VaultBroker`` is the production implementation (P1 wiring); the encrypted PG
store is the development backend and is fully implemented here.
"""

from __future__ import annotations

import base64
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from services.mcpgateway.errors import CredentialUnavailable
from services.mcpgateway.repo import CredentialRepo

DEFAULT_TTL_S = 600
MAX_TTL_S = 900


@dataclass(frozen=True)
class UpstreamCredential:
    headers: dict[str, str]
    expires_at: datetime
    lease_id: str


class CredentialBroker(Protocol):
    async def fetch(
        self, tenant_id: str, server_name: str, auth_type: str, auth_ref: str | None
    ) -> UpstreamCredential: ...


def credential_headers(auth_type: str, secret: str) -> dict[str, str]:
    if auth_type == "api_key":
        return {"X-API-Key": secret}
    if auth_type == "bearer":
        return {"Authorization": f"Bearer {secret}"}
    if auth_type in {"oauth2_client_credentials", "oauth2_token_exchange"}:
        return {"Authorization": f"Bearer {secret}"}
    return {}


def _load_key(key_b64: str) -> bytes:
    try:
        key = base64.b64decode(key_b64, validate=True)
    except Exception as exc:  # noqa: BLE001 - configuration error
        raise CredentialUnavailable("credential key is not valid base64") from exc
    if len(key) != 32:
        raise CredentialUnavailable("credential key must be 32 bytes")
    return key


def encrypt_secret(key_b64: str, secret: bytes, *, aad: bytes) -> tuple[bytes, bytes]:
    nonce = os.urandom(12)
    ciphertext = AESGCM(_load_key(key_b64)).encrypt(nonce, secret, aad)
    return ciphertext, nonce


def decrypt_secret(
    key_b64: str, ciphertext: bytes, nonce: bytes, *, aad: bytes
) -> bytes:
    return AESGCM(_load_key(key_b64)).decrypt(nonce, ciphertext, aad)


class StaticCredentialBroker:
    """Deterministic broker for tests and local development."""

    def __init__(
        self, mapping: Mapping[tuple[str, str], UpstreamCredential], *, down: bool = False
    ) -> None:
        self._mapping = dict(mapping)
        self.down = down

    async def fetch(
        self, tenant_id: str, server_name: str, auth_type: str, auth_ref: str | None
    ) -> UpstreamCredential:  # noqa: ARG002
        if self.down:
            raise CredentialUnavailable("credential backend unavailable")
        credential = self._mapping.get((tenant_id, server_name))
        if credential is None:
            raise CredentialUnavailable(
                f"no credential for tenant {tenant_id!r} on {server_name!r}"
            )
        return credential


class CachingCredentialBroker:
    """Lease cache scoped by ``(tenant, server)``; never serves expired leases."""

    def __init__(self, inner: CredentialBroker, *, clock=None) -> None:  # noqa: ANN001
        self._inner = inner
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cache: dict[tuple[str, str], UpstreamCredential] = {}

    async def fetch(
        self, tenant_id: str, server_name: str, auth_type: str, auth_ref: str | None
    ) -> UpstreamCredential:
        key = (tenant_id, server_name)
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and cached.expires_at > now:
            return cached
        try:
            credential = await self._inner.fetch(
                tenant_id, server_name, auth_type, auth_ref
            )
        except CredentialUnavailable:
            if cached is not None and cached.expires_at > now:
                return cached
            raise
        except Exception as exc:  # noqa: BLE001 - any broker failure is unavailable
            if cached is not None and cached.expires_at > now:
                return cached
            raise CredentialUnavailable("credential broker failed") from exc
        self._cache[key] = credential
        return credential


class PGEncryptedBroker:
    """AES-256-GCM credential store for development/tests (spec 2.3)."""

    def __init__(
        self,
        repo: CredentialRepo,
        key_b64: str,
        *,
        ttl_s: int = DEFAULT_TTL_S,
        clock=None,  # noqa: ANN001
    ) -> None:
        if not 0 < ttl_s <= MAX_TTL_S:
            raise CredentialUnavailable("credential ttl outside allowed range")
        self._repo = repo
        self._key = key_b64
        self._ttl = ttl_s
        self._clock = clock or (lambda: datetime.now(UTC))

    async def fetch(
        self, tenant_id: str, server_name: str, auth_type: str, auth_ref: str | None
    ) -> UpstreamCredential:  # noqa: ARG002
        record = await self._repo.get(tenant_id, server_name)
        if record is None:
            raise CredentialUnavailable(
                f"no stored credential for tenant {tenant_id!r} on {server_name!r}"
            )
        try:
            secret = decrypt_secret(
                self._key,
                record.ciphertext,
                record.nonce,
                aad=f"{tenant_id}|{server_name}".encode(),
            ).decode()
        except Exception as exc:  # noqa: BLE001 - decryption failure is unavailable
            raise CredentialUnavailable("stored credential cannot be decrypted") from exc
        now = self._clock()
        return UpstreamCredential(
            headers=credential_headers(auth_type, secret),
            expires_at=now + timedelta(seconds=self._ttl),
            lease_id=uuid.uuid4().hex,
        )