"""Iter4-A1: audit anchors are signed/verified by the KMS-backed signer."""

from __future__ import annotations

from datetime import UTC, date, datetime

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    AuditIntegrityError,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
)
from tidal.adapters.kms import KmsAnchorSigner, LocalEnvelopeKMS
from tidal.audit import entry_with_hash
from tidal.models import GENESIS_HASH, AuditEntry

DAY = date(2026, 11, 22)
NOW = datetime(2026, 11, 22, 23, 30, tzinfo=UTC)
KEY_REF = "kms://tidal/audit-merkle"


def _entries(count: int = 4) -> tuple[AuditEntry, ...]:
    previous = GENESIS_HASH
    entries = []
    for index in range(count):
        raw = AuditEntry(
            entry_id=f"e-{index}",
            tenant_id="tenant-1",
            actor="u-1",
            action="task.submit",
            target=f"task:{index}",
            payload={"index": index},
            ts=datetime(2026, 11, 22, 12, index, tzinfo=UTC),
        )
        entry = entry_with_hash(raw, previous)
        previous = entry.hash
        entries.append(entry)
    return tuple(entries)


def _service(kms: LocalEnvelopeKMS) -> AuditAnchorService:
    signer = KmsAnchorSigner(kms, key_ref=KEY_REF, signer_id="merkle-signer")
    return AuditAnchorService(
        MemoryAuditAnchorRepo(),
        MemoryWormStore(),
        signer,
        audit_admin_id="platform-audit-admin",
    )


async def test_anchor_is_signed_by_kms_and_verifiable() -> None:
    entries = _entries()
    service = _service(LocalEnvelopeKMS(bytes(range(32))))
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    assert anchor.signature.startswith("local:v1:")
    assert anchor.key_ref == KEY_REF
    result = await service.verify_entries(entries, anchor)
    assert result.valid is True
    assert result.signature_valid is True


async def test_anchor_survives_key_rotation() -> None:
    entries = _entries()
    kms = LocalEnvelopeKMS(bytes(range(32)))
    service = _service(kms)
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    assert kms.rotate(KEY_REF) == 2
    result = await service.verify_entries(entries, anchor)
    assert result.valid is True
    assert result.signature_valid is True


async def test_tampered_anchor_root_breaks_signature() -> None:
    entries = _entries()
    service = _service(LocalEnvelopeKMS(bytes(range(32))))
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    tampered = anchor.model_copy(update={"root": "f" * 64})
    try:
        result = await service.verify_entries(entries, tampered)
    except AuditIntegrityError:
        return
    assert result.valid is False


async def test_tampered_audit_entry_is_localized() -> None:
    entries = _entries()
    service = _service(LocalEnvelopeKMS(bytes(range(32))))
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    broken = list(entries)
    broken[2] = broken[2].model_copy(update={"payload": {"index": 99}})
    result = await service.verify_entries(tuple(broken), anchor)
    assert result.valid is False
    assert result.tampered_entry_id == "e-2"