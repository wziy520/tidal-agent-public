"""Append-only audit hash chain and query/verify semantics (US-019)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.schemas.audit import AuditEntryRead, AuditVerifyResult
from tidal.audit import compute_audit_hash
from tidal.models import GENESIS_HASH, AuditEntry


class AuditService:
    def __init__(self, repos: RepoBundle) -> None:
        self._repos = repos
        self._lock = asyncio.Lock()

    async def append(
        self,
        *,
        tenant_id: str | None,
        actor: str,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        payload: dict[str, Any] | None = None,
        request_id: str = "",
        ip: str | None = None,
    ) -> str:
        async with self._lock:
            return await self._append_locked(
                tenant_id=tenant_id,
                actor=actor,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                payload=payload,
                request_id=request_id,
                ip=ip,
            )

    async def _append_locked(
        self,
        *,
        tenant_id: str | None,
        actor: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
        payload: dict[str, Any] | None,
        request_id: str,
        ip: str | None,
    ) -> str:
        now = self._repos.clock()
        total = (await self._repos.audits.query(None, 1, 1))[1]
        enriched: dict[str, Any] = dict(payload or {})
        enriched.update(
            {
                "seq": total + 1,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "request_id": request_id,
            }
        )
        if ip:
            enriched["ip"] = ip
        target = f"{resource_type}:{resource_id}" if resource_id else resource_type
        entry = AuditEntry(
            entry_id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            actor=actor,
            action=action,
            target=target,
            payload=enriched,
            ts=now,
        )
        return await self._repos.audits.append(entry)

    async def query(
        self,
        *,
        tenant_id: str | None,
        actor: str | None = None,
        action: str | None = None,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[AuditEntryRead], int]:
        entries = await self._fetch_chronological(tenant_id)
        lower = _aware(from_ts)
        upper = _aware(to_ts)
        filtered = [
            entry
            for entry in entries
            if (actor is None or entry.actor == actor)
            and (action is None or entry.action == action)
            and (lower is None or entry.ts >= lower)
            and (upper is None or entry.ts <= upper)
        ]
        total = len(filtered)
        start = (page - 1) * limit
        page_items = list(reversed(filtered))[start : start + limit]
        return [self._to_read(entry, index) for index, entry in enumerate(page_items)], total

    async def list_for_resource(
        self,
        *,
        tenant_id: str | None,
        resource_type: str,
        resource_id: str,
        limit: int = 1000,
    ) -> list[AuditEntryRead]:
        """Return audit rows for one resource in chronological order."""

        entries = await self._fetch_chronological(tenant_id)
        rows = [
            self._to_read(entry, index)
            for index, entry in enumerate(entries)
            if _resource_type(entry) == resource_type
            and _resource_id(entry) == resource_id
        ]
        return rows[-limit:]

    async def verify(
        self,
        *,
        tenant_id: str | None,
        from_seq: int = 1,
        to_seq: int | None = None,
    ) -> AuditVerifyResult:
        entries = await self._fetch_chronological(None)
        # Sequence numbers are allocated before the storage append lock, so a
        # second apiserver replica can persist a duplicate ``payload.seq``.
        # Integrity is the hash linkage, not the (advisory) seq metadata:
        # verify by chain position so a concurrent append never looks like
        # tampering.  Deletions are still detected by the prev_hash mismatch.
        upper = to_seq if to_seq is not None else len(entries)
        if from_seq < 1 or upper < from_seq:
            return AuditVerifyResult(
                valid=False, checked=0, first_break_seq=from_seq, head_hash=self._head(entries)
            )
        checked = 0
        previous_hash = GENESIS_HASH
        first_break: int | None = None
        for position, entry in enumerate(entries, start=1):
            if position < from_seq:
                previous_hash = entry.hash
                continue
            if position > upper:
                break
            in_scope = tenant_id is None or entry.tenant_id == tenant_id
            if in_scope:
                checked += 1
            broken = (
                entry.prev_hash != previous_hash
                or entry.hash != compute_audit_hash(previous_hash, entry)
            )
            if broken and in_scope and first_break is None:
                first_break = position
            previous_hash = entry.hash
        return AuditVerifyResult(
            valid=first_break is None,
            checked=checked,
            first_break_seq=first_break,
            head_hash=self._head(entries),
        )

    async def _fetch_chronological(self, tenant_id: str | None) -> list[AuditEntry]:
        return await fetch_audit_entries(self._repos, tenant_id)

    def _to_read(self, entry: AuditEntry, _index: int) -> AuditEntryRead:
        payload = dict(entry.payload)
        resource_type = str(payload.get("resource_type", ""))
        resource_id = payload.get("resource_id")
        if not resource_type:
            resource_type, _, target_id = entry.target.partition(":")
            resource_id = resource_id or (target_id or None)
        return AuditEntryRead(
            seq=self._seq_of(entry, 0),
            ts=entry.ts,
            tenant_id=entry.tenant_id,
            actor=entry.actor,
            action=entry.action,
            resource_type=resource_type or entry.target,
            resource_id=resource_id,
            payload=payload,
            request_id=str(payload.get("request_id", "")),
            ip=payload.get("ip"),
            prev_hash=entry.prev_hash,
            hash=entry.hash,
        )

    @staticmethod
    def _seq_of(entry: AuditEntry, fallback: int) -> int:
        value = entry.payload.get("seq")
        return int(value) if isinstance(value, int) and value >= 0 else fallback

    @staticmethod
    def _head(entries: list[AuditEntry]) -> str:
        return entries[-1].hash if entries else GENESIS_HASH


def _resource_type(entry: Any) -> str:
    payload = entry.payload or {}
    value = payload.get("resource_type")
    if value:
        return str(value)
    return entry.target.partition(":")[0]


def _resource_id(entry: Any) -> str | None:
    payload = entry.payload or {}
    value = payload.get("resource_id")
    if value:
        return str(value)
    _kind, _, target_id = entry.target.partition(":")
    return target_id or None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value


async def fetch_audit_entries(
    repos: RepoBundle, tenant_id: str | None = None
) -> list[AuditEntry]:
    """Fetch the full chain (oldest first) through the paged audit port."""

    entries, total = await repos.audits.query(tenant_id, 1, 1)
    if total == 0:
        return []
    entries, _ = await repos.audits.query(tenant_id, 1, total)
    return list(reversed(entries))