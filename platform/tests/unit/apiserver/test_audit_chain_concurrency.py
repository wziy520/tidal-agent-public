"""Audit integrity: concurrent seq allocation and cross-day anchor linkage."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
from fastapi import FastAPI

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    HmacAnchorSigner,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
    anchor_payload,
)
from services.apiserver.auth.deps import get_current_user
from services.apiserver.auth.jwt import Principal
from services.apiserver.error_mapping import install_exception_handlers
from services.apiserver.routers import audit_proof
from services.apiserver.services.audit_service import AuditService
from tidal.audit import entry_with_hash
from tidal.models import GENESIS_HASH, AuditEntry


async def test_duplicate_seq_from_concurrent_append_is_not_tampering(bundle):
    """Two replicas can compute the same payload.seq before the append lock.

    The hash chain remains authoritative; verification must not report a
    false tamper event just because the advisory sequence metadata repeats.
    """

    now = bundle.clock()
    first = AuditEntry(
        entry_id="a1",
        tenant_id="t1",
        actor="u1",
        action="task.submitted",
        target="task:1",
        payload={"seq": 1},
        ts=now,
    )
    second = AuditEntry(
        entry_id="a2",
        tenant_id="t1",
        actor="u2",
        action="task.submitted",
        target="task:2",
        payload={"seq": 1},
        ts=now,
    )
    await bundle.audits.append(first)
    await bundle.audits.append(second)

    service = AuditService(bundle)
    result = await service.verify(tenant_id=None)
    assert result.valid is True
    assert result.checked == 2


async def test_tampered_payload_is_still_detected_with_positional_verify(bundle):
    now = bundle.clock()
    previous = GENESIS_HASH
    for index in range(2):
        entry = entry_with_hash(
            AuditEntry(
                entry_id=f"e{index}",
                tenant_id="t1",
                actor="u1",
                action="task.submitted",
                target=f"task:{index}",
                payload={"seq": index + 1},
                ts=now,
            ),
            previous,
        )
        previous = entry.hash
        await bundle.audits.append(entry)
    entries = bundle.audits._entries
    entries[1] = entries[1].model_copy(
        update={"payload": {**entries[1].payload, "actor": "evil"}}
    )
    result = await AuditService(bundle).verify(tenant_id=None)
    assert result.valid is False
    assert result.first_break_seq == 2


def _entry(entry_id: str, ts: datetime, previous: str) -> AuditEntry:
    raw = AuditEntry(
        entry_id=entry_id,
        tenant_id="t1",
        actor="u1",
        action="task.submitted",
        target="task:1",
        payload={"seq": 1},
        ts=ts,
    )
    return entry_with_hash(raw, previous)


async def _anchor_service():
    signer = HmacAnchorSigner(
        b"audit-concurrency-test-key-32-bytes",
        key_ref="kms://audit",
        signer_id="signer",
    )
    return AuditAnchorService(
        MemoryAuditAnchorRepo(),
        MemoryWormStore(),
        signer,
        audit_admin_id="audit-admin",
    )


class _EntryReader:
    def __init__(self, entry: AuditEntry) -> None:
        self.entry = entry

    async def get(self, entry_id: str) -> AuditEntry | None:
        return self.entry if entry_id == self.entry.entry_id else None

    async def entries_for_day(self, day: date) -> tuple[AuditEntry, ...]:
        return (self.entry,) if self.entry.ts.date() == day else ()


class _AuditStub:
    async def append(self, **kwargs):  # noqa: ANN003, ANN201 - protocol shape
        del kwargs
        return "hash"


async def test_proof_api_is_tenant_scoped_for_tenant_admins():
    service = await _anchor_service()
    day = date(2026, 11, 20)
    entry = _entry("proof-1", datetime(2026, 11, 20, 10, tzinfo=UTC), GENESIS_HASH)
    await service.anchor_day((entry,), day)

    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(audit_proof.router, prefix="/api/v1")
    app.state.audit_anchor_service = service
    app.state.audit_entry_reader = _EntryReader(entry)
    app.state.audit_service = _AuditStub()
    app.dependency_overrides[get_current_user] = lambda: Principal(
        uid="admin", tenant_id="other-tenant", role="tenant-admin"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/v1/audit/proof/proof-1")
    assert response.status_code == 404
    assert response.json()["success"] is False


async def test_day_two_anchor_is_bound_to_day_one_root():
    service = await _anchor_service()
    day_one = date(2026, 11, 20)
    day_two = day_one + timedelta(days=1)
    first = _entry("d1", datetime(2026, 11, 20, 10, tzinfo=UTC), GENESIS_HASH)
    second = _entry("d2", datetime(2026, 11, 21, 10, tzinfo=UTC), first.hash)
    anchor_one = await service.anchor_day((first,), day_one)
    entries = (second,)
    anchor_two = await service.anchor_day(entries, day_two)

    assert anchor_two.prev_root == anchor_one.root
    verified = await service.verify_entries(entries, anchor_two)
    assert verified.valid is True

    # A valid signature over a forged prev_root must still be rejected: only
    # the cross-day chain check can catch this rewrite.
    forged_payload = anchor_payload(
        day=anchor_two.day,
        start_entry_id=anchor_two.start_entry_id,
        end_entry_id=anchor_two.end_entry_id,
        count=anchor_two.count,
        prev_root="f" * 64,
        root=anchor_two.root,
        key_ref=anchor_two.key_ref,
        signer_id=anchor_two.signer_id,
        deleted_payloads=anchor_two.deleted_payloads,
    )
    swapped = anchor_two.model_copy(
        update={
            "prev_root": "f" * 64,
            "signature": service.signer.sign(forged_payload),
        }
    )
    rejected = await service.verify_entries(entries, swapped)
    assert rejected.valid is False
    assert rejected.reason == "prev_root_mismatch"
    fast = await service.verify_hashes((second.hash,), swapped)
    assert fast.valid is False and fast.reason == "prev_root_mismatch"