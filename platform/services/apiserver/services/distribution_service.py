"""Distribution submission guard, listing and owner-scoped retry (US-024/025)."""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlsplit

import structlog

from services.apiserver.repository.distributions import DistributionStore
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.distribution import (
    Credential,
    CredentialPurpose,
    DistributionRecord,
    DistributionTarget,
    context_refs_from_params,
    distribution_targets_from_params,
)
from tidal.errors import (
    InvalidTransition,
    NotFound,
    TidalError,
    UpstreamError,
    ValidationError,
)
from tidal.ports import CredentialVault, Distributor

logger = structlog.get_logger("tidal.apiserver.distribution")
PURPOSE_BY_KIND: dict[str, CredentialPurpose | None] = {
    "git_push": CredentialPurpose.GIT_PUSH,
    "file_sync": CredentialPurpose.FILE_SYNC,
    "webhook": CredentialPurpose.WEBHOOK,
    "console": None,
}
ALLOWED_WEBHOOK_PORTS = frozenset({80, 443})
RETRYABLE_STATES = frozenset({"failed"})


class DistributionGuard:
    """Validate submitted targets against the owner's registered credentials."""

    def __init__(
        self, vault: CredentialVault | None, settings: APISettings
    ) -> None:
        self._vault = vault
        self._settings = settings

    async def validate_submission(
        self, *, owner_uid: str, params: dict, now: datetime
    ) -> None:
        targets = distribution_targets_from_params(params)
        if params.get("context_refs"):
            context_refs_from_params(params)
        if len(targets) > self._settings.distribution_max_targets:
            raise ValidationError("too many distribution targets")
        if not targets:
            return
        # file_sync/console targets are delivered by the platform into the
        # user's own space and need no user credential; git_push/webhook do.
        needs_vault = any(
            target.kind in {"git_push", "webhook"} for target in targets
        )
        if needs_vault and self._vault is None:
            raise ValidationError("credential vault is not configured")
        credentials = (
            await self._vault.list(owner_uid) if self._vault is not None else []
        )
        for target in targets:
            self._validate_target(target, credentials, now)

    def _validate_target(
        self,
        target: DistributionTarget,
        credentials: list[Credential],
        now: datetime,
    ) -> None:
        purpose = PURPOSE_BY_KIND[target.kind]
        if purpose is None:
            return
        host = _target_host(target)
        if host is None:
            if target.kind != "file_sync":
                raise ValidationError(f"{target.kind} requires a host")
            return
        if target.kind == "webhook":
            _reject_unsafe_webhook(target, host)
        if not _has_active_credential(credentials, purpose, host, now):
            raise ValidationError(
                f"no active {purpose.value} credential registered for host {host!r}"
            )


def _target_host(target: DistributionTarget) -> str | None:
    if target.host:
        return target.host.lower().rstrip(".")
    if target.webhook_url:
        parsed = urlsplit(target.webhook_url)
        return parsed.hostname.lower().rstrip(".") if parsed.hostname else None
    return None


def _reject_unsafe_webhook(target: DistributionTarget, host: str) -> None:
    parsed = urlsplit(target.webhook_url or "")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in ALLOWED_WEBHOOK_PORTS:
        raise ValidationError("webhook port is not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(".localhost"):
            raise ValidationError("webhook destination must be public") from None
        return
    if not address.is_global:
        raise ValidationError("webhook destination must be public")


def _has_active_credential(
    credentials: list[Credential],
    purpose: CredentialPurpose,
    host: str,
    now: datetime,
) -> bool:
    return any(
        credential.purpose == purpose
        and credential.host == host
        and credential.status == "active"
        and (credential.expires_at is None or credential.expires_at > now)
        for credential in credentials
    )


class DistributionService:
    def __init__(
        self,
        store: DistributionStore | None,
        distributor: Distributor | None,
        audit: AuditService,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._distributor = distributor
        self._audit = audit
        self._clock = clock

    def _require_store(self) -> DistributionStore:
        if self._store is None:
            raise UpstreamError("distribution store is not configured")
        return self._store

    async def get(self, record_id: str) -> DistributionRecord | None:
        return await self._require_store().get(record_id)

    async def list_for_task(self, task_id: str) -> list[DistributionRecord]:
        return await self._require_store().list_for_task(task_id)

    async def retry(
        self,
        *,
        principal_uid: str,
        record: DistributionRecord,
        task_owner_uid: str,
        tenant_id: str | None = None,
        request_id: str = "",
    ) -> DistributionRecord:
        if record.owner_uid != task_owner_uid:
            await self._audit_rejected(
                principal_uid, record, tenant_id, "owner_mismatch", request_id
            )
            raise NotFound("distribution not found")
        try:
            updated = await self._execute(record)
        except TidalError as exc:
            await self._audit_rejected(
                principal_uid, record, tenant_id, exc.__class__.__name__, request_id
            )
            raise
        await self._audit.append(
            tenant_id=tenant_id,
            actor=principal_uid,
            action="distribution.retry_requested",
            resource_type="distribution",
            resource_id=record.id,
            payload={
                "distribution_id": record.id,
                "task_id": record.task_id,
                "owner_uid": record.owner_uid,
                "kind": record.target.kind,
                "state": updated.state,
                "attempts": updated.attempts,
            },
            request_id=request_id,
        )
        return updated

    async def _execute(self, record: DistributionRecord) -> DistributionRecord:
        store = self._require_store()
        if self._distributor is not None:
            updated = await self._distributor.execute(record.id)
            await store.save(updated)
            return updated
        if record.state not in RETRYABLE_STATES:
            raise InvalidTransition(record.state, "distributing")
        updated = record.transition("distributing", self._clock())
        await store.save(updated)
        return updated

    async def _audit_rejected(
        self,
        actor: str,
        record: DistributionRecord,
        tenant_id: str | None,
        reason: str,
        request_id: str,
    ) -> None:
        await self._audit.append(
            tenant_id=tenant_id,
            actor=actor,
            action="distribution.retry_rejected",
            resource_type="distribution",
            resource_id=record.id,
            payload={
                "distribution_id": record.id,
                "task_id": record.task_id,
                "state": record.state,
                "reason": reason,
            },
            request_id=request_id,
        )