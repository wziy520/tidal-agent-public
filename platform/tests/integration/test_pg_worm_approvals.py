"""Real PostgreSQL: WORM durability, Merkle-root verifier and approval restart.

Skipped unless ``TIDAL_TEST_PG_DSN`` is configured; migrations run through the
same merged Alembic heads as production.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from services.apiserver.audit_anchor import HmacAnchorSigner, anchor_payload
from tidal.adapters.pg import create_session_factory
from tidal.adapters.pg_anchor import PgAuditAnchorRepo
from tidal.adapters.pg_approval import PgApprovalRepo
from tidal.adapters.pg_lease import PgSensitivePolicyRepo
from tidal.adapters.pg_worm import PgWormStore
from tidal.lease import ApprovalService, ApprovalStatus, SensitiveCredentialPolicy
from tidal.merkle import merkle_root

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
SIGNER = HmacAnchorSigner(
    b"integration-signer-secret-0123456789",
    key_ref="kms://tidal/it",
    signer_id="it-signer",
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="TIDAL_TEST_PG_DSN is not configured"),
]


def _migrate() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(PLATFORM / "alembic.ini"),
            "upgrade",
            "heads",
        ],
        cwd=PLATFORM,
        env={**os.environ, "TIDAL_TEST_PG_DSN": DSN or ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module", autouse=True)
def migrated() -> None:
    _migrate()


@pytest.fixture
async def sessions():
    engine = create_async_engine(DSN or "")
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _clean(sessions, *statements: str) -> None:
    async with sessions() as session:
        for statement in statements:
            await session.execute(sa.text(statement))
        await session.commit()


async def test_worm_object_survives_restart_and_rejects_mutation(sessions) -> None:
    key = "it-worm/audit-anchors/2026-11-22/root.json"
    body = b'{"root":"abc"}'
    writer = PgWormStore(sessions)
    await writer.put_immutable(
        key, body, retain_until=NOW + timedelta(days=365), metadata={"k": "v"}
    )

    # A new adapter instance models a process restart / second replica.
    reader = PgWormStore(sessions)
    assert await reader.get(key) == body
    assert await reader.exists(key) is True

    with pytest.raises(Exception) as overwrite:
        await reader.put_immutable(
            key,
            b'{"root":"tampered"}',
            retain_until=NOW + timedelta(days=365),
            metadata={"k": "v"},
        )
    assert "cannot be overwritten" in str(overwrite.value)
    with pytest.raises(Exception) as deletion:
        await reader.delete(key)
    assert "cannot be deleted" in str(deletion.value)

    # Database-level append-only trigger blocks raw UPDATE/DELETE.
    async with sessions() as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                sa.text("UPDATE worm_object SET body = :b WHERE key = :k"),
                {"b": b"raw", "k": key},
            )
        await session.rollback()
    assert await reader.get(key) == body


async def test_merkle_root_persists_and_verifier_detects_tampering(sessions) -> None:
    await _clean(sessions, "DELETE FROM audit_anchor WHERE anchor_id LIKE 'it-%'")
    hashes = ["a" * 64, "b" * 64, "c" * 64]
    root = merkle_root(hashes)
    day = date(2026, 11, 22)
    payload = anchor_payload(
        day=day,
        start_entry_id="it-e1",
        end_entry_id="it-e3",
        count=3,
        prev_root="0" * 64,
        root=root,
        key_ref=SIGNER.key_ref,
        signer_id=SIGNER.signer_id,
        deleted_payloads=(),
    )
    from services.apiserver.audit_anchor import AuditAnchor

    anchor = AuditAnchor(
        anchor_id="it-anchor-root",
        day=day,
        start_entry_id="it-e1",
        end_entry_id="it-e3",
        count=3,
        prev_root="0" * 64,
        root=root,
        signature=SIGNER.sign(payload),
        key_ref=SIGNER.key_ref,
        signer_id=SIGNER.signer_id,
        created_at=NOW,
    )
    await PgAuditAnchorRepo(sessions).append_root(anchor)

    restarted = PgAuditAnchorRepo(sessions)
    loaded = await restarted.get(anchor.anchor_id)
    assert loaded == anchor
    assert await restarted.latest_root(day) == root

    from services.apiserver.audit_anchor import AuditAnchorService

    service = AuditAnchorService(restarted, PgWormStore(sessions), SIGNER,
                                 audit_admin_id="it-admin")
    assert (await service.verify_hashes(hashes, loaded)).valid is True
    tampered = ["a" * 64, "d" * 64, "c" * 64]
    result = await service.verify_hashes(tampered, loaded)
    assert result.valid is False and result.reason == "root_mismatch"


async def test_approvals_persist_across_replicas_and_expire(sessions) -> None:
    await _clean(
        sessions,
        "DELETE FROM credential_approval WHERE approval_id LIKE 'it-%' "
        "OR credential_id LIKE 'it-%'",
        "DELETE FROM sensitive_credential_policy WHERE credential_id LIKE 'it-%'",
    )
    policy_repo = PgSensitivePolicyRepo(sessions)
    await policy_repo.save(
        SensitiveCredentialPolicy(
            credential_id="it-cred",
            requires_approval=True,
            approver_roles=frozenset({"tenant-admin"}),
            max_ttl_s=3600,
        )
    )
    replica_a = ApprovalService(
        policy_repo, PgApprovalRepo(sessions), clock=lambda: NOW
    )
    approval = await replica_a.request(
        "it-cred",
        task_id="it-task",
        owner_uid="it-owner",
        reason="production repo push",
        ttl_s=600,
    )
    assert approval is not None
    assert approval.status is ApprovalStatus.PENDING

    # Replica B / post-restart reads the same pending request.
    replica_b_repo = PgApprovalRepo(sessions)
    pending = await replica_b_repo.get(approval.approval_id)
    assert pending is not None and pending.status is ApprovalStatus.PENDING
    # Pending is also visible by task (multi-replica reconciliation).
    assert [row.approval_id for row in await replica_b_repo.by_task("it-task")] == [
        approval.approval_id
    ]

    replica_b = ApprovalService(
        policy_repo, replica_b_repo, clock=lambda: NOW
    )
    approved = await replica_b.approve(
        approval.approval_id,
        actor_uid="it-admin",
        roles={"tenant-admin"},
    )
    assert approved.status is ApprovalStatus.APPROVED
    assert await PgApprovalRepo(sessions).get(approval.approval_id) == approved

    expired = approved.model_copy(
        update={
            "approval_id": "it-approval-expired",
            "status": ApprovalStatus.PENDING,
            "expires_at": NOW - timedelta(seconds=1),
            "approvals": (),
            "decided_at": None,
        }
    )
    await PgApprovalRepo(sessions).save(expired)
    assert await PgApprovalRepo(sessions).sweep_expired(NOW) >= 1
    swept = await PgApprovalRepo(sessions).get("it-approval-expired")
    assert swept is not None and swept.status is ApprovalStatus.EXPIRED