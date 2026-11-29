from __future__ import annotations

import pytest

from tests.conftest import make_audit_entry
from tidal.audit import (
    GENESIS_HASH,
    compute_audit_hash,
    entry_with_hash,
    verify_chain,
)
from tidal.errors import Conflict


def test_compute_hash__deterministic__same_input_same_output():
    entry = make_audit_entry()
    first = compute_audit_hash(GENESIS_HASH, entry)
    second = compute_audit_hash(GENESIS_HASH, entry)
    assert first == second
    assert len(first) == 64
    int(first, 16)  # valid hex


def test_compute_hash__different_prev__changes_hash():
    entry = make_audit_entry()
    assert compute_audit_hash(GENESIS_HASH, entry) != compute_audit_hash("f" * 64, entry)


def test_compute_hash__different_content__changes_hash():
    assert compute_audit_hash(
        GENESIS_HASH, make_audit_entry(payload={"k": "v"})
    ) != compute_audit_hash(GENESIS_HASH, make_audit_entry(payload={"k": "other"}))


def test_entry_with_hash__fills_prev_and_hash():
    parent = entry_with_hash(make_audit_entry(entry_id="e-1"), GENESIS_HASH)
    child = entry_with_hash(make_audit_entry(entry_id="e-2"), parent.hash)
    assert child.prev_hash == parent.hash
    assert child.hash == compute_audit_hash(parent.hash, make_audit_entry(entry_id="e-2"))
    assert child.hash != parent.hash


def test_verify_chain__valid_three_entries__true():
    entries = []
    prev = GENESIS_HASH
    for i in range(3):
        entry = entry_with_hash(make_audit_entry(entry_id=f"e-{i}", payload={"i": i}), prev)
        entries.append(entry)
        prev = entry.hash
    assert verify_chain(entries) is True


def test_verify_chain__tampered_payload__false():
    first = entry_with_hash(make_audit_entry(entry_id="e-1"), GENESIS_HASH)
    second = entry_with_hash(make_audit_entry(entry_id="e-2"), first.hash)
    tampered = second.model_copy(update={"payload": {"evil": True}})
    assert verify_chain([first, tampered]) is False


def test_verify_chain__tampered_hash__false():
    first = entry_with_hash(make_audit_entry(entry_id="e-1"), GENESIS_HASH)
    tampered = first.model_copy(update={"hash": "f" * 64})
    assert verify_chain([tampered]) is False


def test_verify_chain__broken_prev_link__false():
    first = entry_with_hash(make_audit_entry(entry_id="e-1"), GENESIS_HASH)
    orphan = entry_with_hash(make_audit_entry(entry_id="e-2"), "a" * 64)
    assert verify_chain([first, orphan]) is False


def test_verify_chain__empty__true():
    assert verify_chain([]) is True


@pytest.mark.asyncio
async def test_memory_audit__append_builds_chain(audit_repo):
    first = await audit_repo.append(make_audit_entry(entry_id="e-1"))
    second = await audit_repo.append(make_audit_entry(entry_id="e-2"))
    entries, total = await audit_repo.query(None, 1, 10)
    assert total == 2
    # Query is newest-first (audit_log index is (tenant_id, ts DESC)).
    assert entries[1].prev_hash == GENESIS_HASH
    assert entries[0].prev_hash == first
    assert entries[0].hash == second
    assert await audit_repo.verify_chain() is True


@pytest.mark.asyncio
async def test_memory_audit__explicit_wrong_prev__conflict(audit_repo):
    await audit_repo.append(make_audit_entry(entry_id="e-1"))
    with pytest.raises(Conflict):
        await audit_repo.append(make_audit_entry(entry_id="e-2", prev_hash="a" * 64))


@pytest.mark.asyncio
async def test_memory_audit__query_filters_and_paginates(audit_repo):
    for i in range(5):
        tenant = "tenant-1" if i % 2 == 0 else "tenant-2"
        await audit_repo.append(make_audit_entry(entry_id=f"e-{i}", tenant_id=tenant))
    entries, total = await audit_repo.query("tenant-2", 1, 10)
    assert total == 2
    assert {e.tenant_id for e in entries} == {"tenant-2"}
    page1, _ = await audit_repo.query(None, 1, 2)
    page2, _ = await audit_repo.query(None, 2, 2)
    assert len(page1) == 2 and len(page2) == 2
    assert {e.entry_id for e in page1}.isdisjoint({e.entry_id for e in page2})


@pytest.mark.asyncio
async def test_memory_audit__tamper_detected(audit_repo):
    first = await audit_repo.append(make_audit_entry(entry_id="e-1"))
    await audit_repo.append(make_audit_entry(entry_id="e-2"))
    # Simulate out-of-band tampering with the stored payload.
    audit_repo._entries[0] = audit_repo._entries[0].model_copy(  # noqa: SLF001
        update={"payload": {"tampered": True}}
    )
    assert first
    assert await audit_repo.verify_chain() is False