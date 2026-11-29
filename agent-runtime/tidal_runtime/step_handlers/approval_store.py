"""Durable approval storage and the human approval service.

``FileApprovalStore`` keeps approval records in a JSON file written with an
atomic replace so an approved gate survives process restarts.  Production may
swap in the platform approval repository by implementing the same
``ApprovalStore`` protocol.  ``ApprovalService`` is the approve/reject entry
point used by the approval API; it enforces approver membership, expiry and
the pending/approved/rejected state machine.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tidal.adapters.filelock import file_lock

from tidal_runtime.step_handlers.approval_gate import ApprovalRecord


def record_to_dict(record: ApprovalRecord) -> dict[str, Any]:
    return {
        "approval_id": record.approval_id,
        "action": record.action,
        "args_hash": record.args_hash,
        "approvers": list(record.approvers),
        "approved_by": list(record.approved_by),
        "required": record.required,
        "state": record.state,
        "created_at": record.created_at.isoformat(),
        "expires_at": record.expires_at.isoformat(),
        "token": record.token,
        "task_id": record.task_id,
        "tenant_id": record.tenant_id,
        "owner_uid": record.owner_uid,
        "policy": record.policy,
        "note": record.note,
    }


def record_from_dict(payload: Mapping[str, Any]) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=str(payload["approval_id"]),
        action=str(payload.get("action", "")),
        args_hash=str(payload.get("args_hash", "")),
        approvers=tuple(str(uid) for uid in payload.get("approvers", ())),
        approved_by=tuple(str(uid) for uid in payload.get("approved_by", ())),
        required=int(payload.get("required", 0)),
        state=str(payload.get("state", "pending")),
        created_at=datetime.fromisoformat(str(payload["created_at"])),
        expires_at=datetime.fromisoformat(str(payload["expires_at"])),
        token=str(payload.get("token", "")),
        task_id=str(payload.get("task_id", "")),
        tenant_id=str(payload.get("tenant_id", "")),
        owner_uid=str(payload.get("owner_uid", "")),
        policy=str(payload.get("policy", "")),
        note=str(payload.get("note", "")),
    )


class FileApprovalStore:
    """Shared-volume approval store with cross-process read-modify-write.

    A bare ``os.replace`` prevents torn files but not lost updates when two
    replicas approve different approvers concurrently.  The flock window covers
    load + mutate + write, so every replica converges on the same record.
    """

    def __init__(self, path: str | Path, *, lock_timeout_s: float = 10.0) -> None:
        self._path = Path(path)
        self._lock_timeout_s = lock_timeout_s

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        payload = self._load().get(approval_id)
        return record_from_dict(payload) if isinstance(payload, Mapping) else None

    async def upsert(self, record: ApprovalRecord) -> ApprovalRecord:
        def apply(records: dict[str, Any]) -> ApprovalRecord:
            records[record.approval_id] = record_to_dict(record)
            return record

        return self._mutate(apply)

    async def approve(
        self, approval_id: str, uid: str, now: datetime | None = None
    ) -> ApprovalRecord:
        def apply(records: dict[str, Any]) -> ApprovalRecord:
            record = _record(records, approval_id)
            _check_approver(record, uid)
            moment = now or datetime.now(UTC)
            if record.state == "rejected":
                raise ValueError("approval rejected")
            if moment >= record.expires_at:
                raise ValueError("approval expired")
            updated = record.with_approval(uid, moment)
            records[approval_id] = record_to_dict(updated)
            return updated

        return self._mutate(apply)

    async def reject(self, approval_id: str, uid: str) -> ApprovalRecord:
        def apply(records: dict[str, Any]) -> ApprovalRecord:
            record = _record(records, approval_id)
            _check_approver(record, uid)
            updated = replace(record, state="rejected")
            records[approval_id] = record_to_dict(updated)
            return updated

        return self._mutate(apply)

    async def _require(self, approval_id: str) -> ApprovalRecord:
        return _record(self._load(), approval_id)

    def _mutate(
        self, mutator: Callable[[dict[str, Any]], ApprovalRecord]
    ) -> ApprovalRecord:
        with file_lock(self._path, timeout_s=self._lock_timeout_s):
            records = self._load()
            result = mutator(records)
            self._write(records)
            return result

    def _load(self) -> dict[str, Any]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ValueError(f"approval store unreadable: {exc}") from exc
        if not text.strip():
            return {}
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError("approval store is corrupt") from exc
        records = payload.get("approvals") if isinstance(payload, Mapping) else None
        return dict(records) if isinstance(records, Mapping) else {}

    def _write(self, records: Mapping[str, Any]) -> None:
        directory = self._path.parent
        directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "approvals": dict(records)},
            sort_keys=True,
            indent=2,
        )
        temporary: Path
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=directory,
            prefix=".approvals-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, self._path)
            except OSError as exc:
                temporary.unlink(missing_ok=True)
                raise ValueError(f"approval store write failed: {exc}") from exc


class ApprovalService:
    """Approve/reject operations shared by the approval API and tests."""

    def __init__(self, store: Any, *, clock: Any = None) -> None:
        self._store = store
        self._clock = clock or (lambda: datetime.now(UTC))

    async def approve(self, approval_id: str, uid: str) -> ApprovalRecord:
        record = await self._require(approval_id)
        _check_approver(record, uid)
        now = self._clock()
        if now >= record.expires_at:
            raise ValueError("approval expired")
        if record.state == "rejected":
            raise ValueError("approval rejected")
        updated = record.with_approval(uid, now)
        return await self._store.upsert(updated)

    async def reject(self, approval_id: str, uid: str) -> ApprovalRecord:
        record = await self._require(approval_id)
        _check_approver(record, uid)
        if record.state == "rejected":
            return record
        return await self._store.upsert(replace(record, state="rejected"))

    async def _require(self, approval_id: str) -> ApprovalRecord:
        record = await self._store.get(approval_id)
        if record is None:
            raise ValueError(f"unknown approval: {approval_id}")
        return record


def _record(records: Mapping[str, Any], approval_id: str) -> ApprovalRecord:
    payload = records.get(approval_id)
    if not isinstance(payload, Mapping):
        raise ValueError(f"unknown approval: {approval_id}")
    return record_from_dict(payload)


def _check_approver(record: ApprovalRecord, uid: str) -> None:
    if uid not in record.approvers:
        raise ValueError("approver is not listed on the approval record")