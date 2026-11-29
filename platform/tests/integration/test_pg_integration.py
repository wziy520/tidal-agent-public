"""Real PostgreSQL integration (skipped unless TIDAL_TEST_PG_DSN is set).

Covers the Alembic bootstrap, the service-local PG tables and the queue's
``FOR UPDATE SKIP LOCKED`` claim semantics under concurrency.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from services.mcpgateway.schemas import (
    EncryptedCredential,
    McpServer,
    TenantGrant,
    ToolState,
    ToolVersion,
)
from services.mcpgateway.wiring.pg_repos import (
    PgCredentialRepo,
    PgGrantRepo,
    PgServerRepo,
    PgToolVersionRepo,
)
from services.runner.models import RunMetadata
from services.runner.wiring.pg_metadata import PgRunMetadataRepo
from services.scheduler.adapters.pg import PgSchedulerQueue, PgSchedulerTaskStore
from services.wiring.pg_models import McpServerRow, RunMetadataRow
from tidal.adapters.pg import (
    PgQueueRepo,
    PgTaskRepo,
    PgTenantRepo,
    create_session_factory,
)
from tidal.models import QueueEntry, Task, TaskType, Tenant, TenantQuota
from tidal.statemachine import TaskState

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not DSN, reason="TIDAL_TEST_PG_DSN is not configured"
    ),
]


def _migrate() -> None:
    env = {**os.environ, "TIDAL_PG_DSN": DSN or "", "TIDAL_TEST_PG_DSN": DSN or ""}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(PLATFORM / "alembic.ini"),
            "upgrade",
            # Independent migration branches may coexist (e.g. E2 and E3);
            # apply every head instead of assuming a single linear chain.
            "heads",
        ],
        cwd=PLATFORM,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module", autouse=True)
def migrated() -> None:
    _migrate()


async def test_service_local_tables_are_writable() -> None:
    engine = create_async_engine(DSN or "")
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await session.execute(text("DELETE FROM mcp_servers WHERE name = 'it-server'"))
            await session.execute(
                text("DELETE FROM run_metadata WHERE task_id = 'it-task-1'")
            )
            session.add(
                McpServerRow(
                    name="it-server",
                    base_url="https://mcp.example.com",
                    enabled=True,
                    created_by="it",
                )
            )
            session.add(
                RunMetadataRow(
                    task_id="it-task-1",
                    tenant_id="it-tenant",
                    attempt=1,
                    updated_at=NOW,
                )
            )
            await session.commit()
            servers = await session.scalar(
                select(func.count())
                .select_from(McpServerRow)
                .where(McpServerRow.name == "it-server")
            )
            metadata = await session.scalar(
                select(RunMetadataRow).where(RunMetadataRow.task_id == "it-task-1")
            )
        assert servers == 1
        assert metadata is not None and metadata.attempt == 1
    finally:
        await engine.dispose()


def _task(task_id: str) -> Task:
    return Task(
        id=task_id,
        tenant_id="it-tenant",
        owner_uid="it-user",
        task_type=TaskType.CODE_DEV,
        title=f"task {task_id}",
        params={},
        state=TaskState.QUEUED,
        created_at=NOW,
        updated_at=NOW,
        queued_at=NOW,
    )


async def test_skip_locked_never_hands_out_the_same_entry() -> None:
    engine = create_async_engine(DSN or "")
    sessions = create_session_factory(engine)
    task_ids = [f"it-task-{index:02d}" for index in range(6)]
    try:
        async with sessions() as session:
            await session.execute(text("DELETE FROM queue_entries WHERE task_id LIKE 'it-task-%'"))
            await session.execute(text("DELETE FROM tasks WHERE id LIKE 'it-task-%'"))
            await session.execute(text("DELETE FROM tenants WHERE id = 'it-tenant'"))
            await session.commit()
        await PgTenantRepo(sessions).save(
            Tenant(
                id="it-tenant",
                owner_uid="it-user",
                display_name="integration",
                namespace="tidal-u-it-user",
                quota=TenantQuota(),
                created_at=NOW,
            )
        )
        tasks = PgTaskRepo(sessions)
        queue = PgQueueRepo(sessions, claim_lease_s=30)
        for index, task_id in enumerate(task_ids):
            await tasks.save(_task(task_id))
            await queue.enqueue(
                QueueEntry(
                    task_id=task_id,
                    tenant_id="it-tenant",
                    priority=50,
                    enqueue_seq=index,
                    queued_at=NOW,
                    est_cpu=2.0,
                    est_mem_gb=4.0,
                )
            )
        first, second = await asyncio.gather(
            queue.dequeue_batch(3, frozenset()),
            queue.dequeue_batch(3, frozenset()),
        )
        claimed_first = {entry.task_id for entry in first}
        claimed_second = {entry.task_id for entry in second}
        assert len(claimed_first) == 3
        assert len(claimed_second) == 3
        assert claimed_first.isdisjoint(claimed_second)
    finally:
        await engine.dispose()

async def test_pg_registry_and_run_metadata_adapters_round_trip() -> None:
    from tidal.errors import Conflict

    engine = create_async_engine(DSN or "")
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await session.execute(text("DELETE FROM mcp_credentials"))
            await session.execute(text("DELETE FROM mcp_tenant_grants"))
            await session.execute(text("DELETE FROM mcp_tool_versions"))
            await session.execute(text("DELETE FROM mcp_servers"))
            await session.execute(text("DELETE FROM run_metadata"))
            await session.commit()

        servers = PgServerRepo(sessions)
        server = McpServer(
            name="it-server",
            base_url="https://mcp.example.com",
            tool_allowlist={"echo": "L2"},
            visible_tenants=("it-tenant",),
            enabled=True,
            created_by="it",
            created_at=NOW,
            updated_at=NOW,
        )
        await servers.save(server)
        assert await servers.get("it-server") == server
        listed, total = await servers.list(1, 10, enabled=True)
        assert total == 1 and listed[0].name == "it-server"

        versions = PgToolVersionRepo(sessions)
        version = ToolVersion(
            server_name="it-server",
            tool_name="echo",
            tool_uid="a" * 64,
            schema_hash="b" * 64,
            schema_doc={"name": "echo"},
            state=ToolState.ACTIVE,
            approved_by="it",
            approved_at=NOW,
            discovered_at=NOW,
        )
        await versions.save(version)
        assert await versions.get("it-server", "echo", "a" * 64) == version
        assert await versions.get_active("it-server", "echo") == version
        assert await versions.latest("it-server", "echo") == version
        assert [item.tool_name for item in await versions.list("it-server")] == ["echo"]
        assert await versions.last_discovered_at("it-server") == NOW

        grants = PgGrantRepo(sessions)
        grant = TenantGrant(
            tenant_id="it-tenant",
            server_name="it-server",
            tool_levels={"echo": "L1"},
            created_by="it",
            created_at=NOW,
        )
        await grants.save(grant)
        assert await grants.get("it-tenant", "it-server") == grant
        assert await grants.list_for_server("it-server") == [grant]

        credentials = PgCredentialRepo(sessions)
        credential = EncryptedCredential(
            tenant_id="it-tenant",
            server_name="it-server",
            ciphertext=b"cipher",
            nonce=b"nonce",
            updated_at=NOW,
        )
        await credentials.put(credential)
        assert await credentials.get("it-tenant", "it-server") == credential

        meta_repo = PgRunMetadataRepo(sessions)
        meta = RunMetadata(
            task_id="it-meta-1",
            tenant_id="it-tenant",
            job_name="tidal-itmeta1",
            namespace="tidal-u-it",
            attempt=1,
            updated_at=NOW,
        )
        await meta_repo.save(meta)
        assert await meta_repo.get("it-meta-1") == meta
        assert await meta_repo.by_job_name("tidal-itmeta1") == meta
        heartbeat = await meta_repo.record_heartbeat(
            "it-meta-1", NOW, 2, 100, 5.0, NOW
        )
        assert heartbeat is not None and heartbeat.last_step == 2
        drained = await meta_repo.mark_drain(
            "it-meta-1", "window_closing", NOW, NOW
        )
        assert drained is not None and drained.drain_reason == "window_closing"

        stale = meta.model_copy(update={"updated_at": NOW.replace(year=2025)})
        with pytest.raises(Conflict):
            await meta_repo.save(stale)
    finally:
        await engine.dispose()


async def test_scheduler_cas_and_reclaim_on_real_postgres() -> None:
    """P0-1/P0-2: DB-clock CAS transitions no longer Conflict; claims reclaim."""

    engine = create_async_engine(DSN or "")
    sessions = create_session_factory(engine)
    task_id = "it-cas-task-1"
    tenant_id = "it-cas-tenant"
    try:
        task_repo = PgTaskRepo(sessions)
        tenant_repo = PgTenantRepo(sessions)
        now = datetime.now(UTC)
        await tenant_repo.save(
            Tenant(
                id=tenant_id,
                owner_uid="it-user",
                display_name="CAS tenant",
                kind="employee",
                namespace="tidal-u-it-cas",
                quota=TenantQuota(),
                created_at=now,
            )
        )
        await task_repo.save(
            Task(
                id=task_id,
                tenant_id=tenant_id,
                owner_uid="it-user",
                task_type=TaskType.CODE_DEV,
                title="CAS audit",
                params={},
                priority=50,
                state=TaskState.QUEUED,
                created_at=now,
                updated_at=now,
                queued_at=now,
            )
        )
        store = PgSchedulerTaskStore(task_repo, sessions)

        # P0-1: two consecutive transitions must both commit (the old code
        # conflicted on the second because of the Python/DB clock mismatch).
        first = await store.cas_transition(
            task_id, TaskState.QUEUED, TaskState.ADMITTED, datetime.now(UTC)
        )
        assert first is not None and first[0].state is TaskState.ADMITTED
        second = await store.cas_transition(
            task_id, TaskState.ADMITTED, TaskState.RUNNING, datetime.now(UTC)
        )
        assert second is not None and second[0].state is TaskState.RUNNING
        stored = await task_repo.get(task_id)
        assert stored is not None and stored.state is TaskState.RUNNING

        # P0-2: an expired CLAIMED row is returned to QUEUED by reclaim.
        queue = PgSchedulerQueue(sessions, claim_lease_s=30)
        async with sessions() as session:
            await session.execute(text("DELETE FROM queue_entries"))
            await session.commit()
        await queue.enqueue(
            QueueEntry(
                task_id=task_id,
                tenant_id=tenant_id,
                priority=50,
                queued_at=now,
                enqueue_seq=999_001,
                est_cpu=1.0,
                est_mem_gb=1.0,
                run_after=now,
            )
        )
        claimed = await queue.dequeue_batch(10, frozenset())
        assert [entry.task_id for entry in claimed] == [task_id]
        async with sessions() as session:
            await session.execute(
                text(
                    "UPDATE queue_entries SET claim_expires_at = now() - interval '1 second' "
                    "WHERE task_id = :task_id"
                ),
                {"task_id": task_id},
            )
            await session.commit()
        assert await queue.reclaim_expired() == 1
        async with sessions() as session:
            state = await session.scalar(
                text("SELECT state FROM queue_entries WHERE task_id = :task_id"),
                {"task_id": task_id},
            )
        assert state == "QUEUED"
    finally:
        async with sessions() as session:
            await session.execute(
                text("DELETE FROM queue_entries WHERE task_id = :task_id"),
                {"task_id": task_id},
            )
            await session.execute(
                text("DELETE FROM tasks WHERE id = :task_id"),
                {"task_id": task_id},
            )
            await session.execute(
                text("DELETE FROM tenants WHERE id = :tenant_id"),
                {"tenant_id": tenant_id},
            )
            await session.commit()
        await engine.dispose()
