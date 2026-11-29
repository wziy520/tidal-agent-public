"""Real PostgreSQL: workflow approval-gate persistence across replicas."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tidal.adapters.pg import create_session_factory
from tidal.adapters.pg_task_approval import PgTaskApprovalStore
from tidal.task_approval import TaskApproval

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)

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


async def _clean(sessions) -> None:
    async with sessions() as session, session.begin():
        await session.execute(sa.text("DELETE FROM task_approvals"))


def _record(**overrides) -> TaskApproval:
    values = {
        "approval_id": "ap-pg-1",
        "task_id": "task-pg-1",
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "action": "release",
        "args_hash": "hash",
        "approvers": ("rev1", "rev2"),
        "approved_by": (),
        "required": 2,
        "state": "pending",
        "policy": "four_eyes",
        "note": "L4 release",
        "token": "approval:v1:x",
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return TaskApproval(**values)


async def test_approval_survives_replica_boundary(sessions) -> None:
    await _clean(sessions)
    writer = PgTaskApprovalStore(sessions)
    reader = PgTaskApprovalStore(sessions)

    await writer.upsert(_record())
    loaded = await reader.get("ap-pg-1")
    assert loaded is not None
    assert loaded.approvers == ("rev1", "rev2")

    signed = loaded.with_approval("rev1", NOW)
    await writer.upsert(signed)
    # A second replica (new store instance, same PG) observes the signature.
    reread = await reader.get("ap-pg-1")
    assert reread is not None
    assert reread.approved_by == ("rev1",)
    assert reread.state == "pending"

    approved = reread.with_approval("rev2", NOW)
    await writer.upsert(approved)
    final = await reader.get("ap-pg-1")
    assert final is not None and final.state == "approved"
    listed = await reader.list_for_task("task-pg-1")
    assert [item.approval_id for item in listed] == ["ap-pg-1"]
    await _clean(sessions)


async def test_stale_signature_is_rejected_by_cas_and_retried(sessions) -> None:
    """Two approvers read the same generation: only one CAS wins, then retries."""

    await _clean(sessions)
    writer = PgTaskApprovalStore(sessions)
    reader = PgTaskApprovalStore(sessions)
    await writer.upsert(_record())

    stale_a = await writer.get("ap-pg-1")
    stale_b = await reader.get("ap-pg-1")
    assert stale_a is not None and stale_b is not None

    first = stale_a.with_approval("rev1", NOW)
    second = stale_b.with_approval("rev2", NOW)
    assert await writer.compare_and_swap(first, expected=stale_a) is not None
    assert await reader.compare_and_swap(second, expected=stale_b) is None

    latest = await reader.get("ap-pg-1")
    assert latest is not None and latest.approved_by == ("rev1",)
    retried = latest.with_approval("rev2", NOW)
    assert await writer.compare_and_swap(retried, expected=latest) is not None

    final = await reader.get("ap-pg-1")
    assert final is not None
    assert set(final.approved_by) == {"rev1", "rev2"}
    assert final.state == "approved"
    await _clean(sessions)


async def test_concurrent_upserts_merge_signatures_under_row_lock(sessions) -> None:
    """Sandbox re-dispatch racing an API signature must not lose either."""

    await _clean(sessions)
    setup = PgTaskApprovalStore(sessions)
    await setup.upsert(_record())

    left_store = PgTaskApprovalStore(sessions)
    right_store = PgTaskApprovalStore(sessions)
    left = await left_store.get("ap-pg-1")
    right = await right_store.get("ap-pg-1")
    assert left is not None and right is not None

    await asyncio.gather(
        left_store.upsert(left.with_approval("rev1", NOW)),
        right_store.upsert(right.with_approval("rev2", NOW)),
    )

    final = await setup.get("ap-pg-1")
    assert final is not None
    assert set(final.approved_by) == {"rev1", "rev2"}
    await _clean(sessions)