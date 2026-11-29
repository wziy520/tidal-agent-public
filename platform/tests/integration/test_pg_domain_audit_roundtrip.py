"""Real PostgreSQL round-trips for the domain-audit persistence fixes.

Set ``TIDAL_TEST_PG_DSN`` (e.g. ``postgresql+asyncpg://postgres:tidal@localhost:55432/tidal_audit``)
to run.  The schema is created from the current SQLAlchemy metadata, so this
also verifies the new columns/migrations agree with the models.
"""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
from sqlalchemy import text

from tests.conftest import FIXED_NOW, make_task, make_tenant
from tidal.adapters import pg, pg_lease
from tidal.lease import CredentialLease, LeaseStatus
from tidal.models import TenantQuota
from tidal.org import DataLevel
from tidal.statemachine import TaskState

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="TIDAL_TEST_PG_DSN is not configured"),
]


@pytest.fixture
async def env():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(DSN, pool_pre_ping=True)
    await pg.create_schema(engine, reference=FIXED_NOW)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE audit_log, usage_records, task_events, queue_entries, "
                "tasks, tenants, gate_state RESTART IDENTITY CASCADE"
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield engine, factory
    await engine.dispose()


async def test_tenant_governance_and_quota_roundtrip(env):
    _, factory = env
    repo = pg.PgTenantRepo(factory)
    tenant = make_tenant(
        kind="org_unit",
        org_unit_id="bu-1",
        bu="bu-auto",
        data_domain="battery",
        sovereignty_profile="airgap_b",
        quota=TenantQuota(
            storage_gb=10.0, mcp_calls_per_day=4, egress_gb=1.5
        ),
    )
    await repo.save(tenant)
    restored = await repo.get(tenant.id)
    assert restored == tenant
    assert restored.org_unit_id == "bu-1"
    assert restored.quota.mcp_calls_per_day == 4

    listed, total = await repo.list(1, 10)
    assert total == 1 and listed[0].data_domain == "battery"
    owned = await repo.by_owner(tenant.owner_uid)
    assert owned[0].sovereignty_profile == "airgap_b"


async def test_task_abac_roundtrip_and_scheduler_clock_alignment(env):
    _, factory = env
    tenants = pg.PgTenantRepo(factory)
    repo = pg.PgTaskRepo(factory)
    await tenants.save(make_tenant())
    task = make_task(
        org_unit_id="bu-1",
        project_id="p-1",
        data_level=DataLevel.L3,
        zone="Z2",
        state=TaskState.QUEUED,
        queued_at=FIXED_NOW,
    )
    await repo.save(task)
    restored = await repo.get(task.id)
    assert restored.data_level is DataLevel.L3
    assert restored.org_unit_id == "bu-1"
    assert restored.project_id == "p-1"
    assert restored.zone == "Z2"

    # Emulate the scheduler CAS: the DB clock advances the row and the adapter
    # adopts the returned timestamp; the follow-up upsert must not conflict.
    async with factory() as session, session.begin():
        db_now = await session.scalar(
            text(
                "UPDATE tasks SET state = 'ADMITTED', updated_at = now() "
                "WHERE id = :id RETURNING updated_at"
            ),
            {"id": task.id},
        )
    admitted, _ = task.transition(TaskState.ADMITTED, db_now)
    await repo.save(admitted)
    reloaded = await repo.get(task.id)
    assert reloaded.state is TaskState.ADMITTED

    # A genuinely stale snapshot is still rejected.
    with pytest.raises(pg.Conflict):
        await repo.save(task)


async def test_task_clearance_reviewer_and_batch_roundtrip(env):
    _, factory = env
    tenants = pg.PgTenantRepo(factory)
    repo = pg.PgTaskRepo(factory)
    await tenants.save(make_tenant())
    task = make_task(
        data_level=DataLevel.L3,
        clearance="L3",
        reviewer_uid="rev-1",
        batch_id="batch-1",
        batch_index=1,
        batch_size=3,
        parent_task_id="parent-1",
        state=TaskState.QUEUED,
        queued_at=FIXED_NOW,
    )
    await repo.save(task)
    restored = await repo.get(task.id)
    assert restored.clearance == "L3"
    assert restored.data_level is DataLevel.L3
    assert restored.reviewer_uid == "rev-1"
    assert restored.batch_id == "batch-1"
    assert restored.batch_index == 1
    assert restored.batch_size == 3
    assert restored.parent_task_id == "parent-1"

    rows, total = await repo.list("tenant-1", None, 1, 10)
    assert total == 1 and rows[0].batch_id == "batch-1"


async def test_lease_revoke_cannot_be_resurrected_by_renew(env):
    _, factory = env
    from tidal.adapters.pg_lease import _METADATA

    async with factory() as session, session.begin():
        conn = await session.connection()
        await conn.run_sync(_METADATA.create_all)
        # Isolation: the shared integration database may already carry these
        # fixed ids from a previous run (the table is not part of the fixture
        # TRUNCATE list because it is created on demand).
        await session.execute(
            text("DELETE FROM credential_lease WHERE lease_id = 'l-1'")
        )
    repo = pg_lease.PgLeaseRepo(factory)
    lease = CredentialLease(
        lease_id="l-1",
        credential_id="c-1",
        task_id="t-1",
        owner_uid="u-1",
        issued_at=FIXED_NOW,
        expires_at=FIXED_NOW + timedelta(seconds=100),
        ttl_s=100,
    )
    await repo.create(lease)
    renewed = lease.renewed(FIXED_NOW + timedelta(seconds=10), 100)

    async def do_revoke():
        await repo.save(lease.revoked(FIXED_NOW + timedelta(seconds=10), "sec"))

    revoke_task = asyncio.create_task(do_revoke())
    await revoke_task
    with pytest.raises(pg.Conflict):
        await repo.save(renewed)
    stored = await repo.get("l-1")
    assert stored.status is LeaseStatus.REVOKED
    assert stored.revoke_reason == "sec"

    expired = await repo.sweep_expired(FIXED_NOW + timedelta(days=1))
    assert expired == 0  # revoked rows are not re-labelled as expired