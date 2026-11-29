"""Credential registration, metadata listing and revocation (vault admin)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from tidal.adapters.vault_crypto import (
    DEFAULT_CREDENTIAL_TTL_S,
    as_buffer,
    credential_aad,
    envelope_encrypt,
    validate_scope,
    zero_buffer,
)
from tidal.distribution import Credential, CredentialPurpose, normalize_host
from tidal.errors import ForbiddenError, NotFound, ValidationError


class CredentialAdminMixin:
    """Mixin for :class:`Vault`; relies on the host's store/policy/audit."""

    _now: Any
    _store: Any
    _policy: Any
    _kms: Any
    _metrics: Any
    _alert: Any
    _admins: frozenset[str]
    _max_ttl: int
    _max_secret: int

    async def register(
        self,
        owner_uid: str,
        purpose: CredentialPurpose | str,
        host: str,
        scope: dict[str, Any],
        plaintext: bytes,
        ttl_s: int | None = None,
    ) -> Credential:
        now = self._now()
        purpose_enum, hostname, buffer, ttl = self._registration_inputs(
            owner_uid, purpose, host, scope, plaintext, ttl_s
        )
        cred_id = uuid.uuid4().hex
        aad = credential_aad(cred_id, owner_uid, purpose_enum, hostname)
        try:
            ciphertext, wrapped = await envelope_encrypt(self._kms, buffer, aad=aad)
        finally:
            zero_buffer(buffer)
        credential = Credential(
            id=cred_id,
            owner_uid=owner_uid,
            purpose=purpose_enum,
            host=hostname,
            scope=dict(scope),
            ciphertext=ciphertext,
            dek_wrapped=wrapped,
            expires_at=now + timedelta(seconds=ttl),
            created_at=now,
        )
        await self._persist_registration(credential)
        self._metrics.record("register", "allowed")
        return credential.metadata_only()

    def _registration_inputs(
        self,
        owner_uid: str,
        purpose: CredentialPurpose | str,
        host: str,
        scope: dict[str, Any],
        plaintext: bytes,
        ttl_s: int | None,
    ) -> tuple[CredentialPurpose, str, bytearray, int]:
        if not isinstance(owner_uid, str) or not owner_uid:
            raise ValidationError("owner_uid must not be empty")
        try:
            purpose_enum = CredentialPurpose(purpose)
        except ValueError as exc:
            raise ValidationError(f"unknown credential purpose: {purpose!r}") from exc
        hostname = normalize_host(host)
        if not self._policy.is_allowed(owner_uid, hostname):
            raise ValidationError(f"host is not registered: {hostname!r}")
        validate_scope(purpose_enum, scope)
        buffer = as_buffer(plaintext, "plaintext")
        ttl = DEFAULT_CREDENTIAL_TTL_S if ttl_s is None else ttl_s
        if (
            not len(buffer)
            or len(buffer) > self._max_secret
            or isinstance(ttl, bool)
            or not isinstance(ttl, int)
            or not 0 < ttl <= self._max_ttl
        ):
            zero_buffer(buffer)
            raise ValidationError("credential secret or ttl is outside bounds")
        return purpose_enum, hostname, buffer, ttl

    async def _persist_registration(self, credential: Credential) -> None:
        await self._store.save(credential)
        try:
            await self._write_audit(
                "credential.register",
                credential.owner_uid,
                {
                    "credential_id": credential.id,
                    "owner_uid": credential.owner_uid,
                    "purpose": credential.purpose.value,
                    "host": credential.host,
                    "expires_at": credential.expires_at.isoformat()
                    if credential.expires_at
                    else None,
                },
            )
        except Exception:
            await self._store.save(credential.revoked())
            raise

    async def revoke(self, cred_id: str, actor_uid: str) -> None:
        credential = await self._store.get(cred_id)
        if credential is None:
            raise NotFound("credential not found")
        if actor_uid != credential.owner_uid and actor_uid not in self._admins:
            await self._write_audit(
                "credential.denied",
                actor_uid,
                {"credential_id": cred_id, "reason": "revoke_not_authorised"},
            )
            self._metrics.record("revoke", "denied")
            self._alert(
                "credential_binding_violation",
                {"credential_id": cred_id, "reason": "revoke_not_authorised"},
            )
            raise ForbiddenError("credential revoke not authorised")
        if credential.status != "revoked":
            await self._store.save(credential.revoked())
        await self._write_audit(
            "credential.revoke",
            actor_uid,
            {"credential_id": cred_id, "owner_uid": credential.owner_uid},
        )
        # P1-6: a leaked/revoked credential must also kill already-issued
        # leases and JIT tokens; otherwise they stay usable until their TTL.
        cascade = getattr(self, "_revoke_credential_dependents", None)
        if cascade is not None:
            await cascade(cred_id, actor_uid)
        self._metrics.record("revoke", "allowed")

    async def list(self, owner_uid: str) -> list[Credential]:
        items = await self._store.list_by_owner(owner_uid)
        return [credential.metadata_only() for credential in items]