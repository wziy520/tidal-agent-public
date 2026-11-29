"""User credential vault: fail-closed JIT access over envelope-encrypted data.

The vault is the only component that ever sees credential plaintext.  ``use()``
verifies a triple owner binding before decrypting, yields a zeroizable buffer,
and revokes the credential on abnormal use.  Every operation is audited.
Crypto/host-policy primitives live in :mod:`tidal.adapters.vault_crypto`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from datetime import datetime, timedelta
from typing import Any

from tidal.adapters.vault_admin import CredentialAdminMixin
from tidal.adapters.vault_crypto import (
    DEFAULT_CREDENTIAL_TTL_S as DEFAULT_CREDENTIAL_TTL_S,
)
from tidal.adapters.vault_crypto import (
    KMS,
    CredentialStore,
    HostPolicy,
    JitTokenRecord,
    JitTokenRegistry,
    LocalKMS,
    MemoryCredentialStore,
    MemoryJitTokenRegistry,
    NullVaultMetrics,
    TaskWindow,
    append_audit,
    credential_aad,
    default_alert,
    remaining_ttl,
    zero_buffer,
)
from tidal.adapters.vault_crypto import MAX_CREDENTIAL_TTL_S as MAX_CREDENTIAL_TTL_S
from tidal.adapters.vault_crypto import MAX_JIT_TTL_S as MAX_JIT_TTL_S
from tidal.adapters.vault_crypto import MAX_SECRET_BYTES as MAX_SECRET_BYTES
from tidal.adapters.vault_crypto import JitTokenMinter as JitTokenMinter
from tidal.adapters.vault_crypto import VaultMetrics as VaultMetrics
from tidal.adapters.vault_crypto import envelope_decrypt as envelope_decrypt
from tidal.adapters.vault_crypto import envelope_encrypt as envelope_encrypt
from tidal.adapters.vault_crypto import scope_is_subset as scope_is_subset
from tidal.adapters.vault_crypto import window_from_task as window_from_task
from tidal.distribution import Credential
from tidal.errors import (
    ForbiddenError,
    NotFound,
    TidalError,
    UpstreamError,
    ValidationError,
)
from tidal.lease import (
    CredentialPolicyClient,
    CredentialUseRequest,
    LeaseService,
    SubjectResolver,
    decide_credential_use,
    decision_allowed,
)
from tidal.models import require_aware
from tidal.ports import AuditRepo

logger = logging.getLogger(__name__)
Alert = Callable[[str, Mapping[str, Any]], None]

__all__ = [
    "DEFAULT_CREDENTIAL_TTL_S",
    "MAX_CREDENTIAL_TTL_S",
    "MAX_JIT_TTL_S",
    "MAX_SECRET_BYTES",
    "CredentialStore",
    "HostPolicy",
    "JitTokenMinter",
    "KMS",
    "LocalKMS",
    "MemoryCredentialStore",
    "NullVaultMetrics",
    "TaskWindow",
    "Vault",
    "VaultMetrics",
    "envelope_decrypt",
    "envelope_encrypt",
    "scope_is_subset",
    "window_from_task",
]


class Vault(CredentialAdminMixin):
    def __init__(
        self,
        kms: KMS,
        *,
        store: CredentialStore | None = None,
        audit: AuditRepo | None = None,
        clock: Callable[[], datetime] | None = None,
        host_policy: HostPolicy | None = None,
        platform_admins: frozenset[str] = frozenset(),
        task_window_lookup: Callable[[str], Awaitable[TaskWindow | None]] | None = None,
        token_minter: JitTokenMinter | None = None,
        metrics: VaultMetrics | None = None,
        alert: Alert | None = None,
        max_ttl_s: int = MAX_CREDENTIAL_TTL_S,
        max_secret_bytes: int = MAX_SECRET_BYTES,
        policy_client: CredentialPolicyClient | None = None,
        leases: LeaseService | None = None,
        lease_ttl_s: int = MAX_JIT_TTL_S,
        subject_resolver: SubjectResolver | None = None,
        token_registry: JitTokenRegistry | None = None,
    ) -> None:
        self._kms = kms
        self._store = store or MemoryCredentialStore()
        self._audit = audit
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._policy = host_policy or HostPolicy()
        self._admins = platform_admins
        self._lookup = task_window_lookup
        self._minter = token_minter
        self._metrics = metrics or NullVaultMetrics()
        self._alert = alert or default_alert
        self._max_ttl = max_ttl_s
        self._max_secret = max_secret_bytes
        self._authz = policy_client
        self._leases = leases
        self._lease_ttl = lease_ttl_s
        self._subjects = subject_resolver
        # P2-8: token bindings live in an injectable registry (Redis/PG in
        # production) so revoke still works after a process restart.
        self._jit_registry: JitTokenRegistry = (
            token_registry or MemoryJitTokenRegistry()
        )

    def _now(self) -> datetime:
        return require_aware(self._clock())

    def use(
        self, cred_id: str, *, task_id: str, owner_uid: str
    ) -> AbstractAsyncContextManager[bytearray]:
        return self._use_scope(cred_id, task_id, owner_uid)

    @asynccontextmanager
    async def _use_scope(
        self, cred_id: str, task_id: str, owner_uid: str
    ) -> AsyncIterator[bytearray]:
        credential, window, now = await self._authorise(
            cred_id, task_id, owner_uid, event="use"
        )
        await self._authorize_use(credential, window, task_id, credential.owner_uid, now)
        buffer = await self._decrypt_credential(credential)
        try:
            await self._write_audit(
                "credential.use",
                credential.owner_uid,
                {
                    "credential_id": credential.id,
                    "task_id": task_id,
                    "owner_uid": credential.owner_uid,
                    "purpose": credential.purpose.value,
                    "host": credential.host,
                },
            )
        except Exception:
            zero_buffer(buffer)
            raise
        await self._store.save(credential.used(now))
        self._metrics.record("use", "allowed")
        try:
            yield buffer
        except TidalError:
            # Expected platform failures (e.g. upstream 5xx) are retryable and
            # do not imply credential compromise.
            raise
        except Exception:
            await self._auto_revoke(credential, "use_failed", task_id=task_id)
            raise
        finally:
            zero_buffer(buffer)

    async def mint_jit_token(
        self,
        cred_id: str,
        *,
        task_id: str,
        scope: dict[str, Any],
        ttl_s: int,
    ) -> str:
        minter = self._mint_requirements(ttl_s, scope)
        credential, window, now = await self._authorise(
            cred_id, task_id, None, event="jit_mint"
        )
        effective = await self._authorised_ttl(
            credential, window, now, scope, task_id, ttl_s
        )
        await self._authorize_use(
            credential, window, task_id, credential.owner_uid, now, scope=scope
        )
        buffer = await self._decrypt_credential(credential)
        token = await self._exchange(minter, credential, scope, buffer, effective, task_id)
        await self._register_minted(credential, task_id, token, now, effective)
        return token

    def _mint_requirements(self, ttl_s: int, scope: dict[str, Any]) -> JitTokenMinter:
        if self._minter is None:
            raise ForbiddenError("JIT token minting is not configured")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
            raise ValidationError("jit ttl must be a positive integer")
        if not isinstance(scope, dict):
            raise ValidationError("jit scope must be an object")
        return self._minter

    async def _authorised_ttl(
        self,
        credential: Credential,
        window: TaskWindow,
        now: datetime,
        scope: dict[str, Any],
        task_id: str,
        ttl_s: int,
    ) -> int:
        if not scope_is_subset(scope, credential.scope):
            await self._deny(
                "scope_escalation", credential, task_id, credential.owner_uid,
                event="jit_mint",
            )
        effective = min(ttl_s, MAX_JIT_TTL_S)
        remaining = remaining_ttl(credential, window, now)
        if remaining is not None:
            effective = min(effective, remaining)
        if effective <= 0:
            await self._deny(
                "outside_task_window", credential, task_id, credential.owner_uid,
                event="jit_mint",
            )
        return effective

    async def _exchange(
        self,
        minter: JitTokenMinter,
        credential: Credential,
        scope: dict[str, Any],
        buffer: bytearray,
        ttl_s: int,
        task_id: str,
    ) -> str:
        try:
            token = await minter.exchange(
                host=credential.host, scope=dict(scope), secret=buffer,
                ttl_s=ttl_s,
            )
        except Exception as exc:  # noqa: BLE001 - upstream exchange failure
            await self._write_audit(
                "credential.jit_mint_failed",
                credential.owner_uid,
                {"credential_id": credential.id, "task_id": task_id},
            )
            self._metrics.record("jit_mint", "denied")
            raise UpstreamError("JIT token exchange failed") from exc
        finally:
            zero_buffer(buffer)
        if not isinstance(token, str) or not token:
            raise UpstreamError("JIT token exchange returned no token")
        return token

    async def _register_minted(
        self,
        credential: Credential,
        task_id: str,
        token: str,
        now: datetime,
        ttl_s: int,
    ) -> None:
        record = JitTokenRecord(
            token=token,
            task_id=task_id,
            owner_uid=credential.owner_uid,
            credential_id=credential.id,
            expires_at=now + timedelta(seconds=ttl_s),
            record_id=uuid.uuid4().hex,
        )
        await self._jit_registry.add(record)
        await self._write_audit(
            "credential.jit_mint",
            credential.owner_uid,
            {
                "credential_id": credential.id,
                "task_id": task_id,
                "host": credential.host,
                "ttl_s": ttl_s,
            },
        )
        self._metrics.record("jit_mint", "allowed")

    async def _revoke_records(
        self, records: list[JitTokenRecord], *, actor: str, reason: str
    ) -> int:
        revoked = 0
        for record in records:
            revoked += 1
            try:
                if self._minter is not None:
                    await self._minter.revoke(record.token)
                await self._jit_registry.remove(record)
                await self._write_audit(
                    "credential.jit_revoke",
                    actor,
                    {
                        "task_id": record.task_id,
                        "credential_id": record.credential_id,
                        "reason": reason,
                        "expires_at": record.expires_at.isoformat(),
                    },
                )
            except Exception:  # noqa: BLE001 - revocation is best effort
                logger.warning(
                    "jit token revocation failed for task %s", record.task_id
                )
        return revoked

    async def revoke_jit_tokens(self, task_id: str) -> int:
        records = await self._jit_registry.by_task(task_id)
        revoked = await self._revoke_records(
            records, actor="system:distributor", reason="task_finished"
        )
        if self._leases is not None:
            with suppress(Exception):
                await self._leases.revoke_task(
                    task_id, reason="task_finished", actor="system:distributor"
                )
        return revoked

    async def revoke_credential_tokens(self, credential_id: str) -> int:
        """Revoke every JIT token minted from one credential (leak response)."""

        records = await self._jit_registry.by_credential(credential_id)
        return await self._revoke_records(
            records, actor="system:vault", reason="credential_revoked"
        )

    async def _revoke_credential_dependents(
        self, credential_id: str, actor_uid: str
    ) -> None:
        """Cascade a credential revoke to its leases and JIT tokens (P1-6)."""

        if self._leases is not None:
            with suppress(Exception):
                await self._leases.revoke_for_credential(
                    credential_id,
                    reason="credential_revoked",
                    actor=actor_uid,
                )
        with suppress(Exception):
            await self.revoke_credential_tokens(credential_id)

    async def revoke_owner(
        self, owner_uid: str, *, reason: str = "offboarding", actor: str = "system:identity"
    ) -> dict[str, int]:
        """Offboarding entry point: revoke every task token and lease of an owner."""

        leases_revoked = 0
        if self._leases is not None:
            leases_revoked = await self._leases.revoke_prefix(
                owner_uid=owner_uid,
                reason=reason,
                actor=actor,
            )
        task_ids = await self._jit_registry.owner_tasks(owner_uid)
        jit_revoked = 0
        for task_id in task_ids:
            jit_revoked += await self.revoke_jit_tokens(task_id)
        return {"jit_tokens": jit_revoked, "leases": leases_revoked}

    async def _authorise(
        self,
        cred_id: str,
        task_id: str,
        owner_uid: str | None,
        *,
        event: str,
    ) -> tuple[Credential, TaskWindow, datetime]:
        credential = await self._binding_credential(
            cred_id, task_id, owner_uid, event
        )
        window = await self._task_window(credential, task_id, owner_uid, event)
        now = self._now()
        await self._check_active(credential, task_id, window, now, event)
        return credential, window, now

    async def _binding_credential(
        self, cred_id: str, task_id: str, owner_uid: str | None, event: str
    ) -> Credential:
        credential = await self._store.get(cred_id)
        if credential is None:
            await self._write_audit(
                "credential.denied",
                owner_uid or "unknown",
                {
                    "credential_id": cred_id,
                    "task_id": task_id,
                    "reason": "unknown_credential",
                },
            )
            self._metrics.record(event, "denied")
            self._alert(
                "credential_binding_violation",
                {"credential_id": cred_id, "task_id": task_id, "reason": "unknown_credential"},
            )
            raise NotFound("credential not found")
        if owner_uid is not None and credential.owner_uid != owner_uid:
            await self._deny(
                "owner_mismatch", credential, task_id, owner_uid, event=event
            )
        return credential

    async def _task_window(
        self,
        credential: Credential,
        task_id: str,
        owner_uid: str | None,
        event: str,
    ) -> TaskWindow:
        actor = owner_uid or credential.owner_uid
        if self._lookup is None:
            await self._deny(
                "task_lookup_unconfigured", credential, task_id, actor, event=event
            )
        window = await self._lookup(task_id)  # type: ignore[misc]
        if window is None:
            await self._deny("task_unknown", credential, task_id, actor, event=event)
        if window.owner_uid != credential.owner_uid:
            await self._deny(
                "task_owner_mismatch", credential, task_id, window.owner_uid, event=event
            )
        if owner_uid is not None and window.owner_uid != owner_uid:
            await self._deny(
                "task_owner_mismatch", credential, task_id, owner_uid, event=event
            )
        return window

    async def _check_active(
        self,
        credential: Credential,
        task_id: str,
        window: TaskWindow,
        now: datetime,
        event: str,
    ) -> None:
        if not self._policy.is_allowed(credential.owner_uid, credential.host):
            await self._deny(
                "host_blocked", credential, task_id, credential.owner_uid, event=event
            )
        if credential.status == "revoked":
            await self._deny(
                "revoked", credential, task_id, credential.owner_uid, event=event
            )
        if credential.expires_at is not None and credential.expires_at <= now:
            await self._store.save(credential.expired())
            await self._write_audit(
                "credential.expired",
                credential.owner_uid,
                {"credential_id": credential.id, "task_id": task_id},
            )
            self._metrics.record(event, "denied")
            raise ForbiddenError("credential access denied")
        if not window.contains(now):
            await self._auto_revoke(
                credential,
                "outside_task_window",
                event=event,
                task_id=window.task_id,
            )
            raise ForbiddenError("credential access denied")

    async def _decrypt_credential(self, credential: Credential) -> bytearray:
        aad = credential_aad(
            credential.id, credential.owner_uid, credential.purpose, credential.host
        )
        try:
            return await envelope_decrypt(
                self._kms, credential.ciphertext, credential.dek_wrapped, aad=aad
            )
        except Exception as exc:  # noqa: BLE001 - tamper/corruption revokes
            await self._auto_revoke(credential, "decrypt_failed")
            raise ForbiddenError("credential access denied") from exc

    async def _deny(
        self,
        reason: str,
        credential: Credential,
        task_id: str,
        owner_uid: str,
        *,
        event: str,
        code: str | None = None,
    ) -> None:
        await self._write_audit(
            "credential.denied",
            owner_uid,
            {
                "credential_id": credential.id,
                "task_id": task_id,
                "reason": reason,
                "purpose": credential.purpose.value,
                "host": credential.host,
            },
        )
        self._metrics.record(event, "denied")
        self._alert(
            "credential_binding_violation",
            {"credential_id": credential.id, "task_id": task_id, "reason": reason},
        )
        raise ForbiddenError("credential access denied", code=code)

    async def _auto_revoke(
        self,
        credential: Credential,
        reason: str,
        *,
        event: str = "use",
        task_id: str | None = None,
    ) -> None:
        if credential.status != "revoked":
            await self._store.save(credential.revoked())
        await self._write_audit(
            "credential.auto_revoke",
            credential.owner_uid,
            {"credential_id": credential.id, "reason": reason},
        )
        self._metrics.record(event, "auto_revoke")
        self._alert(
            "credential_auto_revoke",
            {"credential_id": credential.id, "reason": reason},
        )
        if task_id is not None and self._leases is not None:
            with suppress(Exception):
                await self._leases.revoke_task(
                    task_id, reason=reason, actor="system:vault"
                )
        # A credential revoked for abnormal use must also lose any JIT tokens
        # it already minted.
        with suppress(Exception):
            await self.revoke_credential_tokens(credential.id)

    async def _authorize_use(
        self,
        credential: Credential,
        window: TaskWindow,
        task_id: str,
        owner_uid: str,
        now: datetime,
        *,
        scope: dict[str, Any] | None = None,
    ) -> None:
        """PEP-3 policy decision + lease binding, both before decryption."""

        await self._authorize_policy(credential, task_id, owner_uid)
        if self._leases is None:
            return
        remaining = remaining_ttl(credential, window, now)
        ttl = self._lease_ttl if remaining is None else min(self._lease_ttl, remaining)
        if ttl <= 0:
            await self._deny(
                "outside_task_window",
                credential,
                task_id,
                owner_uid,
                event="use",
                code="lease_expired",
            )
        await self._leases.ensure_active(
            credential.id,
            task_id=task_id,
            owner_uid=owner_uid,
            ttl_s=ttl,
            host=credential.host,
            scope=dict(scope or credential.scope),
            window_closes_at=window.closes_at,
            credential_expires_at=credential.expires_at,
            now=now,
        )

    async def _authorize_policy(
        self, credential: Credential, task_id: str, owner_uid: str
    ) -> None:
        if self._authz is None:
            return
        subject = None
        if self._subjects is not None:
            try:
                subject = await self._subjects(owner_uid, self._now())
            except Exception:  # noqa: BLE001 - directory outage denies use
                await self._deny(
                    "policy_denied",
                    credential,
                    task_id,
                    owner_uid,
                    event="use",
                    code="policy_denied",
                )
        request = CredentialUseRequest(
            credential_id=credential.id,
            task_id=task_id,
            owner_uid=owner_uid,
            host=credential.host,
            scope=dict(credential.scope),
            subject=subject,
        )
        try:
            allowed = decision_allowed(
                await decide_credential_use(self._authz, request)
            )
        except Exception:  # noqa: BLE001 - policy outage denies credential use
            allowed = False
        if not allowed:
            await self._deny(
                "policy_denied",
                credential,
                task_id,
                owner_uid,
                event="use",
                code="policy_denied",
            )

    async def _write_audit(self, action: str, actor: str, payload: dict[str, Any]) -> None:
        await append_audit(self._audit, action, actor, payload, now=self._now())