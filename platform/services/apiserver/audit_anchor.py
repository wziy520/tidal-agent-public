"""WORM audit anchoring, Merkle proofs and tamper localization (Spec 10 §3).

Daily audit batches are reduced to a Merkle root, signed with a KMS key that is
separate from the audit administrator, and written to an Object-Lock (WORM)
bucket before the anchor becomes visible.  Verification checks count, hash-chain
integrity, root and signature; ``verify_entries`` localizes a tampered entry via
the hash chain while ``proof_for`` produces per-entry Merkle proofs.

The module is deliberately free of FastAPI and database imports so it can be
unit-tested and reused by the apiserver router, CLI tooling and DR drills.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tidal.audit import compute_audit_hash
from tidal.errors import TidalError, ValidationError
from tidal.merkle import merkle_proof, merkle_root, verify_root
from tidal.models import AuditEntry, require_aware
from tidal.sovereignty import DataLevel, retention_days_for

__all__ = [
    "AuditAnchor",
    "AuditAnchorRepo",
    "AuditAnchorService",
    "AuditIntegrityError",
    "AuditProof",
    "AuditVerification",
    "AnchorSigner",
    "AnchorValidationError",
    "FailingWormStore",
    "GENESIS_ROOT",
    "HmacAnchorSigner",
    "MemoryAuditAnchorRepo",
    "MemoryWormStore",
    "RetentionTier",
    "WormRecord",
    "WormStore",
    "WormViolation",
    "apply_redaction",
    "audit_retention_tiers",
    "retention_plan",
    "verify_audit_entries",
]

GENESIS_ROOT = "0" * 64
HEX_DIGITS = frozenset("0123456789abcdef")
REDACTED_PAYLOAD: dict[str, bool] = {"_redacted": True}


class AuditIntegrityError(TidalError):
    """The audit batch, anchor or proof failed verification."""

    code = "audit_integrity_violation"
    http_status = 409


class WormViolation(TidalError):
    """An attempted delete or overwrite of a WORM object."""

    code = "worm_violation"
    http_status = 403


class AnchorValidationError(ValidationError, ValueError):
    """Invalid anchor configuration or batch at the domain boundary."""

    code = "validation_error"


class RetentionTier(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: Literal["hot", "warm", "cold"]
    days: int = Field(gt=0)
    media: str


def audit_retention_tiers() -> tuple[RetentionTier, ...]:
    """Hot 180d (cybersecurity law), warm 1y, cold WORM 3y."""

    return (
        RetentionTier(name="hot", days=180, media="postgres"),
        RetentionTier(name="warm", days=365, media="object-storage"),
        RetentionTier(name="cold", days=1095, media="worm-object-lock"),
    )


def retention_plan(level: DataLevel | str) -> tuple[RetentionTier, ...]:
    """Retention ladder; L4 keeps the regulatory three-year cold copy."""

    tiers = list(audit_retention_tiers())
    cold_days = max(tiers[-1].days, retention_days_for(level))
    tiers[-1] = tiers[-1].model_copy(update={"days": cold_days})
    return tuple(tiers)


class WormRecord(BaseModel):
    """Immutable object-store record with Object Lock metadata."""

    model_config = ConfigDict(frozen=True)

    key: str
    body: bytes
    sha256: str
    retain_until: datetime
    lock_mode: Literal["COMPLIANCE", "GOVERNANCE"]
    metadata: dict[str, str] = Field(default_factory=dict)


class WormStore(Protocol):
    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
    ) -> str: ...

    async def get(self, key: str) -> bytes | None: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...


class MemoryWormStore:
    """Test/dev Object-Lock store: writes are immutable, deletes always fail."""

    def __init__(self) -> None:
        self._objects: dict[str, WormRecord] = {}
        self._lock = asyncio.Lock()

    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
    ) -> str:
        if retain_until.tzinfo is None:
            raise AnchorValidationError("retain_until must be timezone-aware")
        digest = hashlib.sha256(body).hexdigest()
        async with self._lock:
            existing = self._objects.get(key)
            if existing is not None:
                if existing.body != body:
                    raise WormViolation(f"WORM object {key!r} cannot be overwritten")
                return digest
            self._objects[key] = WormRecord(
                key=key,
                body=body,
                sha256=digest,
                retain_until=retain_until,
                lock_mode="COMPLIANCE",
                metadata=dict(metadata),
            )
        return digest

    async def get(self, key: str) -> bytes | None:
        record = self._objects.get(key)
        return None if record is None else record.body

    async def delete(self, key: str) -> None:
        raise WormViolation(f"WORM object {key!r} cannot be deleted")

    async def exists(self, key: str) -> bool:
        return key in self._objects

    def records(self) -> dict[str, WormRecord]:
        return dict(self._objects)


class FailingWormStore:
    """Fault-injection double: anchoring must fail closed when WORM is down."""

    async def put_immutable(
        self,
        key: str,
        body: bytes,
        *,
        retain_until: datetime,
        metadata: Mapping[str, str],
    ) -> str:
        raise RuntimeError("worm unavailable")

    async def get(self, key: str) -> bytes | None:
        return None

    async def delete(self, key: str) -> None:
        raise WormViolation("worm unavailable")

    async def exists(self, key: str) -> bool:
        return False


class AnchorSigner(Protocol):
    key_ref: str
    signer_id: str

    def sign(self, payload: bytes) -> str: ...

    def verify(self, payload: bytes, signature: str) -> bool: ...


class HmacAnchorSigner:
    """Offline HMAC signer (dev/test stand-in for a KMS/HSM asymmetric key)."""

    def __init__(self, secret: bytes, *, key_ref: str, signer_id: str) -> None:
        if len(secret) < 16:
            raise AnchorValidationError("anchor signing secret must be at least 16 bytes")
        if not key_ref.strip() or not signer_id.strip():
            raise AnchorValidationError("key_ref and signer_id are required")
        self._secret = secret
        self.key_ref = key_ref
        self.signer_id = signer_id

    def sign(self, payload: bytes) -> str:
        return hmac.new(self._secret, payload, hashlib.sha256).hexdigest()

    def verify(self, payload: bytes, signature: str) -> bool:
        try:
            return hmac.compare_digest(self.sign(payload), signature)
        except (TypeError, ValueError):
            return False


def _canonical_json(payload: Mapping[str, object]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _validate_hex(value: str, field: str) -> str:
    lowered = value.strip().lower()
    if len(lowered) != 64 or any(char not in HEX_DIGITS for char in lowered):
        raise ValueError(f"{field} must be a 64-character hex digest")
    return lowered


class AuditAnchor(BaseModel):
    """Daily signed Merkle root stored in WORM."""

    model_config = ConfigDict(frozen=True)

    anchor_id: str = Field(min_length=1)
    day: date
    start_entry_id: str = Field(min_length=1)
    end_entry_id: str = Field(min_length=1)
    count: int = Field(ge=1)
    prev_root: str
    root: str
    signature: str = Field(min_length=1)
    key_ref: str = Field(min_length=1)
    signer_id: str = Field(min_length=1)
    created_at: datetime
    deleted_payloads: tuple[str, ...] = ()

    @field_validator("prev_root", "root")
    @classmethod
    def _hex_digest(cls, value: str) -> str:
        return _validate_hex(value, "root")

    @field_validator("created_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value

    @property
    def payload(self) -> bytes:
        return anchor_payload(
            day=self.day,
            start_entry_id=self.start_entry_id,
            end_entry_id=self.end_entry_id,
            count=self.count,
            prev_root=self.prev_root,
            root=self.root,
            key_ref=self.key_ref,
            signer_id=self.signer_id,
            deleted_payloads=self.deleted_payloads,
        )

    @property
    def worm_key(self) -> str:
        return f"audit-anchors/{self.day.isoformat()}/{self.anchor_id}.json"


def anchor_payload(
    *,
    day: date,
    start_entry_id: str,
    end_entry_id: str,
    count: int,
    prev_root: str,
    root: str,
    key_ref: str,
    signer_id: str,
    deleted_payloads: Sequence[str],
) -> bytes:
    return _canonical_json(
        {
            "day": day.isoformat(),
            "start_entry_id": start_entry_id,
            "end_entry_id": end_entry_id,
            "count": count,
            "prev_root": prev_root,
            "root": root,
            "key_ref": key_ref,
            "signer_id": signer_id,
            "deleted_payloads": sorted(deleted_payloads),
        }
    )


class AuditVerification(BaseModel):
    model_config = ConfigDict(frozen=True)

    valid: bool
    reason: str
    count: int = 0
    root: str = ""
    signature_valid: bool = False
    tampered_entry_id: str | None = None


class AuditProof(BaseModel):
    model_config = ConfigDict(frozen=True)

    entry_id: str
    anchor_id: str
    day: date
    index: int
    leaf: str
    proof: tuple[str, ...]
    root: str
    signature: str


class AuditAnchorRepo(Protocol):
    async def append_root(self, anchor: AuditAnchor) -> None: ...

    async def latest_anchor(self, day: date) -> AuditAnchor | None: ...

    async def latest_root(self, day: date) -> str | None: ...

    async def get(self, anchor_id: str) -> AuditAnchor | None: ...

    async def anchors(self, day: date) -> list[AuditAnchor]: ...

    async def all_anchors(self) -> list[AuditAnchor]: ...


class MemoryAuditAnchorRepo:
    """In-memory anchor repository used by dev and unit tests."""

    def __init__(self) -> None:
        self._anchors: dict[str, AuditAnchor] = {}
        self._days: dict[date, list[str]] = {}
        self._lock = asyncio.Lock()

    async def append_root(self, anchor: AuditAnchor) -> None:
        async with self._lock:
            existing = self._anchors.get(anchor.anchor_id)
            if existing is not None:
                if existing != anchor:
                    raise AuditIntegrityError("anchor id reused with different content")
                return
            self._anchors[anchor.anchor_id] = anchor
            self._days.setdefault(anchor.day, []).append(anchor.anchor_id)

    async def latest_anchor(self, day: date) -> AuditAnchor | None:
        async with self._lock:
            ids = self._days.get(day, [])
            return self._anchors[ids[-1]] if ids else None

    async def latest_root(self, day: date) -> str | None:
        anchor = await self.latest_anchor(day)
        return None if anchor is None else anchor.root

    async def get(self, anchor_id: str) -> AuditAnchor | None:
        async with self._lock:
            return self._anchors.get(anchor_id)

    async def anchors(self, day: date) -> list[AuditAnchor]:
        async with self._lock:
            return [self._anchors[item] for item in self._days.get(day, [])]

    async def all_anchors(self) -> list[AuditAnchor]:
        async with self._lock:
            return list(self._anchors.values())


def verify_audit_entries(
    entries: Sequence[AuditEntry],
    *,
    allow_redacted: frozenset[str] = frozenset(),
) -> tuple[bool, str | None, str]:
    """Verify linkage and content hashes; return ``(ok, first_bad_id, reason)``."""

    previous = None
    for entry in entries:
        if previous is not None and entry.prev_hash != previous:
            return False, entry.entry_id, "chain_broken"
        expected = compute_audit_hash(entry.prev_hash, entry)
        if entry.hash != expected:
            redacted = (
                entry.entry_id in allow_redacted
                and entry.payload == REDACTED_PAYLOAD
            )
            if not redacted:
                return False, entry.entry_id, "hash_mismatch"
        previous = entry.hash
    return True, None, "ok"


def apply_redaction(
    entries: Sequence[AuditEntry], entry_id: str
) -> tuple[AuditEntry, ...]:
    """Remove a payload for erasure requests while keeping its hash and linkage."""

    updated: list[AuditEntry] = []
    for entry in entries:
        if entry.entry_id == entry_id:
            updated.append(
                entry.model_copy(update={"payload": dict(REDACTED_PAYLOAD)})
            )
        else:
            updated.append(entry)
    return tuple(updated)


class AuditAnchorService:
    """Anchor, verify and prove daily audit batches (fail-closed)."""

    def __init__(
        self,
        repo: AuditAnchorRepo,
        worm: WormStore,
        signer: AnchorSigner,
        *,
        audit_admin_id: str,
        retention_days: int = 1095,
    ) -> None:
        if signer.signer_id == audit_admin_id:
            raise AnchorValidationError(
                "anchor signer must be separated from the audit administrator"
            )
        if retention_days < 1:
            raise AnchorValidationError("retention_days must be positive")
        self.repo = repo
        self.worm = worm
        self.signer = signer
        self.audit_admin_id = audit_admin_id
        self.retention_days = retention_days

    async def anchor_day(
        self,
        entries: Sequence[AuditEntry],
        day: date,
        *,
        now: datetime | None = None,
    ) -> AuditAnchor:
        if not entries:
            raise AnchorValidationError("cannot anchor an empty audit batch")
        now = require_aware(now or datetime.now(UTC), "now")
        for entry in entries:
            require_aware(entry.ts, "entry.ts")
            if entry.ts.date() != day:
                raise AnchorValidationError("all entries must belong to the anchor day")

        valid, bad_entry, reason = verify_audit_entries(entries)
        if not valid:
            raise AuditIntegrityError(
                f"audit chain is broken at {bad_entry}: {reason}"
            )

        root = merkle_root([entry.hash for entry in entries])
        existing = await self.repo.latest_anchor(day)
        if existing is not None:
            if existing.root == root and existing.count == len(entries):
                return existing
            raise AuditIntegrityError("conflicting anchor already exists for day")

        prev_root = await self.repo.latest_root(day - timedelta(days=1))
        prev_root = prev_root or GENESIS_ROOT
        payload = anchor_payload(
            day=day,
            start_entry_id=entries[0].entry_id,
            end_entry_id=entries[-1].entry_id,
            count=len(entries),
            prev_root=prev_root,
            root=root,
            key_ref=self.signer.key_ref,
            signer_id=self.signer.signer_id,
            deleted_payloads=(),
        )
        anchor = AuditAnchor(
            anchor_id=f"anchor-{day.isoformat()}-{root[:12]}",
            day=day,
            start_entry_id=entries[0].entry_id,
            end_entry_id=entries[-1].entry_id,
            count=len(entries),
            prev_root=prev_root,
            root=root,
            signature=self.signer.sign(payload),
            key_ref=self.signer.key_ref,
            signer_id=self.signer.signer_id,
            created_at=now,
        )

        # WORM first: the anchor is evidence even if the hot index write fails.
        await self.worm.put_immutable(
            anchor.worm_key,
            payload,
            retain_until=now + timedelta(days=self.retention_days),
            metadata={"anchor_id": anchor.anchor_id, "root": root},
        )
        await self.repo.append_root(anchor)
        return anchor

    async def verify_entries(
        self, entries: Sequence[AuditEntry], anchor: AuditAnchor
    ) -> AuditVerification:
        if not entries or len(entries) != anchor.count:
            return AuditVerification(
                valid=False,
                reason="count_mismatch",
                count=len(entries),
                root=anchor.root,
            )
        if any(entry.ts.date() != anchor.day for entry in entries):
            return AuditVerification(
                valid=False, reason="day_mismatch", count=len(entries), root=anchor.root
            )
        if (
            entries[0].entry_id != anchor.start_entry_id
            or entries[-1].entry_id != anchor.end_entry_id
        ):
            return AuditVerification(
                valid=False,
                reason="range_mismatch",
                count=len(entries),
                root=anchor.root,
            )

        valid, bad_entry, reason = verify_audit_entries(
            entries, allow_redacted=frozenset(anchor.deleted_payloads)
        )
        if not valid:
            return AuditVerification(
                valid=False,
                reason=reason,
                count=len(entries),
                root=anchor.root,
                tampered_entry_id=bad_entry,
            )

        root = merkle_root([entry.hash for entry in entries])
        if root != anchor.root:
            return AuditVerification(
                valid=False,
                reason="root_mismatch",
                count=len(entries),
                root=anchor.root,
            )

        signature_valid = (
            anchor.key_ref == self.signer.key_ref
            and self.signer.verify(anchor.payload, anchor.signature)
        )
        if not signature_valid:
            return AuditVerification(
                valid=False,
                reason="signature_invalid",
                count=len(entries),
                root=anchor.root,
            )
        if not await self._prev_root_matches(anchor):
            return AuditVerification(
                valid=False,
                reason="prev_root_mismatch",
                count=len(entries),
                root=anchor.root,
            )
        return AuditVerification(
            valid=True,
            reason="ok",
            count=len(entries),
            root=anchor.root,
            signature_valid=True,
        )

    async def verify_hashes(
        self, hashes: Sequence[str], anchor: AuditAnchor
    ) -> AuditVerification:
        """Fast path for large batches: no audit-entry deserialization."""

        if len(hashes) != anchor.count:
            return AuditVerification(
                valid=False,
                reason="count_mismatch",
                count=len(hashes),
                root=anchor.root,
            )
        if not verify_root(hashes, anchor.root):
            return AuditVerification(
                valid=False,
                reason="root_mismatch",
                count=len(hashes),
                root=anchor.root,
            )
        signature_valid = (
            anchor.key_ref == self.signer.key_ref
            and self.signer.verify(anchor.payload, anchor.signature)
        )
        if not signature_valid:
            return AuditVerification(
                valid=False,
                reason="signature_invalid",
                count=len(hashes),
                root=anchor.root,
            )
        if not await self._prev_root_matches(anchor):
            return AuditVerification(
                valid=False,
                reason="prev_root_mismatch",
                count=len(hashes),
                root=anchor.root,
            )
        return AuditVerification(
            valid=True,
            reason="ok",
            count=len(hashes),
            root=anchor.root,
            signature_valid=True,
        )

    async def _prev_root_matches(self, anchor: AuditAnchor) -> bool:
        """Bind each daily anchor to the previous day's signed root.

        Without this a whole day's Merkle root could be replaced together with
        its signature check; the cross-day chain makes such a rewrite visible
        unless the attacker also rewrites every earlier anchor.
        """

        previous = await self.repo.latest_root(anchor.day - timedelta(days=1))
        expected = previous or GENESIS_ROOT
        return anchor.prev_root == expected

    async def proof_for(
        self,
        entry_id: str,
        entries: Sequence[AuditEntry],
        anchor: AuditAnchor,
    ) -> AuditProof:
        verification = await self.verify_entries(entries, anchor)
        if not verification.valid:
            raise AuditIntegrityError(
                f"cannot prove tampered batch: {verification.reason}"
            )
        hashes = [entry.hash for entry in entries]
        try:
            index = next(
                position
                for position, entry in enumerate(entries)
                if entry.entry_id == entry_id
            )
        except StopIteration as exc:
            raise AuditIntegrityError("entry is not part of the anchor") from exc
        return AuditProof(
            entry_id=entry_id,
            anchor_id=anchor.anchor_id,
            day=anchor.day,
            index=index,
            leaf=hashes[index],
            proof=merkle_proof(hashes, index),
            root=anchor.root,
            signature=anchor.signature,
        )

    async def redact_entries(
        self,
        entries: Sequence[AuditEntry],
        entry_id: str,
        anchor: AuditAnchor,
        *,
        now: datetime | None = None,
    ) -> tuple[tuple[AuditEntry, ...], AuditAnchor]:
        """Erase one payload, keep its hash, and signed-anchor the deletion.

        The amendment is a new WORM object and a new signed anchor; the original
        anchor remains immutable evidence of the pre-redaction tree.
        """

        if anchor.deleted_payloads and entry_id in anchor.deleted_payloads:
            return apply_redaction(entries, entry_id), anchor
        verification = await self.verify_entries(entries, anchor)
        if not verification.valid:
            raise AuditIntegrityError(
                f"cannot redact a tampered batch: {verification.reason}"
            )
        if entry_id not in {entry.entry_id for entry in entries}:
            raise AuditIntegrityError("entry is not part of the anchor")
        now = require_aware(now or datetime.now(UTC), "now")
        redacted = apply_redaction(entries, entry_id)
        deleted = tuple(sorted({*anchor.deleted_payloads, entry_id}))
        payload = anchor_payload(
            day=anchor.day,
            start_entry_id=anchor.start_entry_id,
            end_entry_id=anchor.end_entry_id,
            count=anchor.count,
            prev_root=anchor.prev_root,
            root=anchor.root,
            key_ref=self.signer.key_ref,
            signer_id=self.signer.signer_id,
            deleted_payloads=deleted,
        )
        amended = anchor.model_copy(
            update={
                "anchor_id": f"{anchor.anchor_id}-redact-{len(deleted)}",
                "signature": self.signer.sign(payload),
                "created_at": now,
                "deleted_payloads": deleted,
            }
        )
        await self.worm.put_immutable(
            amended.worm_key,
            payload,
            retain_until=now + timedelta(days=self.retention_days),
            metadata={"anchor_id": amended.anchor_id, "root": amended.root},
        )
        await self.repo.append_root(amended)
        return redacted, amended

    async def latest_anchor(self, day: date) -> AuditAnchor | None:
        return await self.repo.latest_anchor(day)