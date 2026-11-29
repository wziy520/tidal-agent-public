"""Pure mapping/validation tests for the new PG WORM/approval adapters."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from services.apiserver.audit_anchor import AnchorValidationError, WormViolation
from tests.conftest import FIXED_NOW
from tests.unit.adapters.test_pg_repos_fake import FakeResult, FakeSession
from tidal.adapters.pg_approval import PgApprovalRepo, _approval, _values
from tidal.adapters.pg_worm import PgWormStore
from tidal.errors import Conflict
from tidal.lease import (
    ApprovalActor,
    ApprovalStatus,
    CredentialApproval,
)


def _approval_model() -> CredentialApproval:
    return CredentialApproval(
        approval_id="appr-1",
        credential_id="cred-1",
        task_id="task-1",
        owner_uid="u-1",
        reason="production repo",
        requested_ttl_s=600,
        status=ApprovalStatus.APPROVED,
        created_at=FIXED_NOW,
        expires_at=FIXED_NOW + timedelta(minutes=15),
        approvals=(
            ApprovalActor(
                uid="admin-1", role="tenant-admin", approved_at=FIXED_NOW
            ),
        ),
        decided_at=FIXED_NOW,
        consumed_by_lease_id="lease-1",
    )


def test_approval_row_roundtrip() -> None:
    approval = _approval_model()
    restored = _approval(_values(approval))
    assert restored == approval


async def test_worm_rejects_naive_retention_and_delete() -> None:
    store = PgWormStore(None)  # type: ignore[arg-type]
    with pytest.raises(AnchorValidationError):
        await store.put_immutable(
            "k",
            b"body",
            retain_until=datetime(2026, 11, 22),
            metadata={},
        )
    with pytest.raises(WormViolation):
        await store.delete("k")


async def test_worm_store_session_operations() -> None:
    store = PgWormStore(None)  # type: ignore[arg-type]
    created = FakeSession(results=[FakeResult(rowcount=1)])
    digest = await store.put_immutable(
        "k",
        b"body",
        retain_until=FIXED_NOW + timedelta(days=1),
        metadata={"m": "1"},
        session=created,
    )
    assert len(digest) == 64
    assert "INSERT INTO worm_object" in str(created.executed[0][0])

    same = FakeSession(
        results=[FakeResult(rowcount=0), FakeResult(rows=[b"body"])]
    )
    assert (
        await store.put_immutable(
            "k",
            b"body",
            retain_until=FIXED_NOW + timedelta(days=1),
            metadata={},
            session=same,
        )
        == digest
    )
    different = FakeSession(
        results=[FakeResult(rowcount=0), FakeResult(rows=[b"other"])]
    )
    with pytest.raises(WormViolation):
        await store.put_immutable(
            "k",
            b"body",
            retain_until=FIXED_NOW + timedelta(days=1),
            metadata={},
            session=different,
        )

    read = FakeSession(results=[FakeResult(rows=[b"body"])])
    assert await store.get("k", session=read) == b"body"
    counted = FakeSession(scalars=[1])
    assert await store.exists("k", session=counted) is True


async def test_approval_repo_session_operations() -> None:
    approval = _approval_model()
    repo = PgApprovalRepo(None)  # type: ignore[arg-type]

    created = FakeSession()
    await repo.create(approval, session=created)
    assert "INSERT INTO credential_approval" in str(created.executed[0][0])

    duplicate = FakeSession(
        results=[IntegrityError("stmt", {}, Exception("dup"))]
    )
    with pytest.raises(Conflict):
        await repo.create(approval, session=duplicate)

    read = FakeSession(results=[FakeResult(rows=[_values(approval)])])
    assert await repo.get(approval.approval_id, session=read) == approval

    by_task = FakeSession(results=[FakeResult(rows=[_values(approval)])])
    assert await repo.by_task("task-1", session=by_task) == [approval]

    updated = FakeSession()
    await repo.save(approval, session=updated)
    assert "ON CONFLICT" in str(updated.executed[0][0])

    swept = FakeSession(results=[FakeResult(rowcount=2)])
    assert await repo.sweep_expired(FIXED_NOW, session=swept) == 2