"""E2-T9: WORM anchoring, Merkle proofs, redaction and tamper localization."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from services.apiserver.audit_anchor import (
    AuditAnchor,
    AuditAnchorService,
    AuditIntegrityError,
    FailingWormStore,
    HmacAnchorSigner,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
    WormViolation,
    audit_retention_tiers,
)
from tidal.audit import entry_with_hash
from tidal.merkle import merkle_root, verify_proof
from tidal.models import GENESIS_HASH, AuditEntry
from tidal.sovereignty import DataLevel

DAY = date(2026, 11, 20)
NOW = datetime(2026, 11, 20, 23, 30, tzinfo=UTC)
SECRET = b"unit-test-merkle-signing-key-32b"


def make_entries(count: int = 4) -> tuple[AuditEntry, ...]:
    previous = GENESIS_HASH
    entries: list[AuditEntry] = []
    for index in range(count):
        raw = AuditEntry(
            entry_id=f"e-{index}",
            tenant_id="tenant-1",
            actor="u-1",
            action="task.submit",
            target=f"task:{index}",
            payload={"index": index},
            ts=datetime(2026, 11, 20, 12, index, tzinfo=UTC),
        )
        entry = entry_with_hash(raw, previous)
        previous = entry.hash
        entries.append(entry)
    return tuple(entries)


def make_service(
    *,
    audit_admin_id: str = "audit-admin",
    repo: MemoryAuditAnchorRepo | None = None,
    worm: MemoryWormStore | None = None,
) -> tuple[AuditAnchorService, MemoryAuditAnchorRepo, MemoryWormStore]:
    repo = repo or MemoryAuditAnchorRepo()
    worm = worm or MemoryWormStore()
    signer = HmacAnchorSigner(SECRET, key_ref="kms://tidal/merkle", signer_id="signer-1")
    service = AuditAnchorService(
        repo,
        worm,
        signer,
        audit_admin_id=audit_admin_id,
        retention_days=1095,
    )
    return service, repo, worm


async def test_anchor_records_root_signature_and_worm() -> None:
    service, repo, worm = make_service()
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)

    assert anchor.count == len(entries)
    assert anchor.root == merkle_root([entry.hash for entry in entries])
    assert anchor.prev_root == GENESIS_HASH
    assert anchor.signature
    assert anchor.key_ref == "kms://tidal/merkle"
    assert await repo.latest_root(DAY) == anchor.root
    records = worm.records()
    assert len(records) == 1
    record = next(iter(records.values()))
    assert record.lock_mode == "COMPLIANCE"
    assert record.retain_until >= NOW + timedelta(days=1095)
    assert record.metadata["root"] == anchor.root


async def test_worm_object_cannot_be_deleted_or_overwritten() -> None:
    worm = MemoryWormStore()
    await worm.put_immutable(
        "a", b"one", retain_until=NOW + timedelta(days=1), metadata={}
    )
    with pytest.raises(WormViolation):
        await worm.delete("a")
    with pytest.raises(WormViolation):
        await worm.put_immutable(
            "a", b"two", retain_until=NOW + timedelta(days=1), metadata={}
        )
    assert await worm.get("a") == b"one"


async def test_empty_day_is_rejected() -> None:
    service, _, _ = make_service()
    with pytest.raises(ValueError):
        await service.anchor_day((), DAY, now=NOW)


async def test_broken_hash_chain_is_not_anchored() -> None:
    service, repo, worm = make_service()
    entries = list(make_entries())
    entries[2] = entries[2].model_copy(update={"prev_hash": "f" * 64})
    with pytest.raises(AuditIntegrityError):
        await service.anchor_day(tuple(entries), DAY, now=NOW)
    assert await repo.latest_root(DAY) is None
    assert worm.records() == {}


async def test_worm_failure_fails_the_anchor_action() -> None:
    repo = MemoryAuditAnchorRepo()
    worm = FailingWormStore()
    signer = HmacAnchorSigner(SECRET, key_ref="kms://tidal/merkle", signer_id="signer-1")
    service = AuditAnchorService(repo, worm, signer, audit_admin_id="audit-admin")
    with pytest.raises(RuntimeError, match="worm unavailable"):
        await service.anchor_day(make_entries(), DAY, now=NOW)
    assert await repo.latest_root(DAY) is None


async def test_signer_must_be_separated_from_audit_admin() -> None:
    with pytest.raises(ValueError):
        make_service(audit_admin_id="signer-1")


async def test_anchor_is_idempotent_but_conflicting_roots_rejected() -> None:
    service, _, _ = make_service()
    entries = make_entries()
    first = await service.anchor_day(entries, DAY, now=NOW)
    second = await service.anchor_day(entries, DAY, now=NOW + timedelta(minutes=1))
    assert first.anchor_id == second.anchor_id
    assert first.root == second.root

    changed = list(entries)
    raw = AuditEntry(
        entry_id="e-new",
        tenant_id="tenant-1",
        actor="u-1",
        action="task.submit",
        target="task:new",
        payload={"index": 99},
        ts=datetime(2026, 11, 20, 13, 0, tzinfo=UTC),
    )
    changed.append(entry_with_hash(raw, entries[-1].hash))
    with pytest.raises(AuditIntegrityError):
        await service.anchor_day(tuple(changed), DAY, now=NOW + timedelta(minutes=2))


async def test_signature_and_root_tampering_detected() -> None:
    service, _, _ = make_service()
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)

    bad_signature = anchor.model_copy(update={"signature": "00" * 32})
    result = await service.verify_entries(entries, bad_signature)
    assert result.valid is False
    assert result.reason == "signature_invalid"

    bad_root = anchor.model_copy(update={"root": "00" * 64})
    result = await service.verify_entries(entries, bad_root)
    assert result.valid is False
    assert result.reason == "root_mismatch"


async def test_tampered_entry_is_located() -> None:
    service, _, _ = make_service()
    entries = list(make_entries())
    anchor = await service.anchor_day(tuple(entries), DAY, now=NOW)

    entries[2] = entries[2].model_copy(update={"payload": {"index": "forged"}})
    result = await service.verify_entries(tuple(entries), anchor)
    assert result.valid is False
    assert result.tampered_entry_id == "e-2"
    assert result.reason in {"hash_mismatch", "chain_broken"}


async def test_proof_verifies_and_tampered_leaf_fails() -> None:
    service, _, _ = make_service()
    entries = make_entries(9)
    anchor = await service.anchor_day(entries, DAY, now=NOW)

    proof = await service.proof_for("e-4", entries, anchor)
    assert verify_proof(proof.leaf, proof.proof, proof.root) is True
    assert proof.index == 4
    assert proof.anchor_id == anchor.anchor_id

    tampered = entries[4].model_copy(update={"payload": {"index": "forged"}})
    with pytest.raises(AuditIntegrityError):
        await service.proof_for(
            "e-4", (*entries[:4], tampered, *entries[5:]), anchor
        )


async def test_redaction_keeps_hash_and_chain_verifiable() -> None:
    service, _, _ = make_service()
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)

    redacted, amended = await service.redact_entries(
        entries, "e-1", anchor, now=NOW + timedelta(hours=1)
    )
    assert redacted[1].hash == entries[1].hash
    assert redacted[1].payload == {"_redacted": True}
    assert amended.deleted_payloads == ("e-1",)
    assert amended.signature != anchor.signature

    without_marker = await service.verify_entries(redacted, anchor)
    assert without_marker.valid is False
    assert without_marker.tampered_entry_id == "e-1"

    with_marker = await service.verify_entries(redacted, amended)
    assert with_marker.valid is True


async def test_verify_hashes_fast_path_matches_root() -> None:
    service, _, _ = make_service()
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    result = await service.verify_hashes([entry.hash for entry in entries], anchor)
    assert result.valid is True
    assert result.count == len(entries)
    result = await service.verify_hashes([entry.hash for entry in entries[:-1]], anchor)
    assert result.valid is False
    assert result.reason == "count_mismatch"


def test_retention_tiers_hot_warm_cold() -> None:
    tiers = audit_retention_tiers()
    assert [tier.name for tier in tiers] == ["hot", "warm", "cold"]
    assert [tier.days for tier in tiers] == [180, 365, 1095]
    assert tiers[-1].media == "worm-object-lock"


def test_anchor_rejects_naive_timestamp() -> None:
    raw = AuditEntry(
        entry_id="e-naive",
        actor="u-1",
        action="x",
        ts=datetime(2026, 11, 20, 12, 0),
    )
    with pytest.raises(ValidationError):
        AuditAnchor(
            anchor_id="a",
            day=DAY,
            start_entry_id="e-naive",
            end_entry_id="e-naive",
            count=1,
            prev_root=GENESIS_HASH,
            root="ab" * 32,
            signature="sig",
            key_ref="kms://k",
            signer_id="s",
            created_at=datetime(2026, 11, 20, 12, 0),
        )
    assert raw.ts.tzinfo is None


async def test_verify_hashes_rejects_different_day_signature() -> None:
    service, _, _ = make_service()
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    other_day = anchor.model_copy(update={"day": date(2026, 11, 21)})
    result = await service.verify_hashes([entry.hash for entry in entries], other_day)
    assert result.valid is False
    assert result.reason == "signature_invalid"


def test_retention_plan_covers_levels() -> None:
    from services.apiserver.audit_anchor import retention_plan

    for level in DataLevel:
        plan = retention_plan(level)
        assert plan[-1].days >= 1095