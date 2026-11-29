"""Real PostgreSQL round-trips for E1/E2/E3/E4 adapters.

Skipped unless ``TIDAL_TEST_PG_DSN`` points at a database where the merged
Alembic heads can be applied.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from services.apiserver.audit_anchor import AuditAnchor
from tidal.adapters.pg import create_session_factory
from tidal.adapters.pg_anchor import PgAuditAnchorRepo
from tidal.adapters.pg_changeset import PgChangesetStore
from tidal.adapters.pg_lease import PgLeaseRepo, PgSensitivePolicyRepo
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.changeset import (
    Changeset,
    ChangesetState,
    ChangesetTarget,
    DistributionPlan,
)
from tidal.errors import Conflict
from tidal.lease import (
    CredentialLease,
    LeaseStatus,
    SensitiveCredentialPolicy,
)
from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
    ProjectGrant,
)
from tidal.quota_tree import OrgQuota

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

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
        env={**os.environ, "TIDAL_PG_DSN": DSN or ""},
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
            await session.execute(text(statement))
        await session.commit()


def _unit(unit_id: str = "it-bu-auto") -> OrgUnit:
    return OrgUnit(
        id=unit_id,
        kind=OrgKind.BU,
        name="Automotive BU",
        path=unit_id.replace("it-", ""),
    )


async def test_org_directory_round_trip_and_quota(sessions) -> None:
    await _clean(
        sessions,
        "DELETE FROM membership WHERE uid LIKE 'it-%'",
        "DELETE FROM project_grant WHERE uid LIKE 'it-%'",
        "DELETE FROM clearance WHERE uid LIKE 'it-%'",
        "DELETE FROM org_quota WHERE org_unit_id LIKE 'it-%'",
        "DELETE FROM org_unit WHERE id LIKE 'it-%'",
    )
    directory = PgOrgDirectory(sessions, clock=lambda: NOW)
    unit = _unit()
    await directory.save(unit)
    assert await directory.get(unit.id) == unit
    assert await directory.by_path("bu-auto") == unit
    assert unit.id in [row.id for row in await directory.children(None)]

    membership = Membership(
        uid="it-u1", org_unit_id=unit.id, valid_from=NOW - timedelta(days=1)
    )
    await directory.save_membership(membership)
    assert await directory.by_uid("it-u1") == membership

    grant = ProjectGrant(
        uid="it-u1",
        project_id="it-proj",
        data_levels=frozenset({DataLevel.L2, DataLevel.L3}),
        sponsor="it-sponsor",
        expires_at=NOW + timedelta(days=1),
    )
    await directory.save_grant(grant)
    assert await directory.list_grants("it-u1") == [grant]
    assert await directory.active_grants("it-u1", NOW) == [grant]
    expired = grant.model_copy(
        update={
            "project_id": "it-old",
            "expires_at": NOW - timedelta(seconds=1),
        }
    )
    await directory.save_grant(expired)
    assert [row.project_id for row in await directory.active_grants("it-u1", NOW)] == [
        "it-proj"
    ]

    clearance = Clearance(
        uid="it-u1",
        level=DataLevel.L3,
        scope="bu-auto",
        basis="it",
        reviewed_at=NOW - timedelta(days=1),
        expires_at=NOW + timedelta(days=1),
    )
    await directory.save_clearance(clearance)
    assert await directory.list_clearances("it-u1") == [clearance]
    assert await directory.active_clearances("it-u1", NOW) == [clearance]

    quota = OrgQuota(org_unit_id=unit.id, max_concurrent=3, borrow_limit=1.0)
    await directory.save_quota(quota)
    assert await directory.get_quota(unit.id) == quota
    assert await directory.list_quotas() == [quota]

    assert await directory.revoke_grants("it-u1", frozenset(), "it") == 2
    await directory.revoke_prefix_memberships("it-u1")
    assert await directory.by_uid("it-u1") is None
    assert await directory.list_clearances("it-u1") == []
    await directory.save(unit.model_copy(update={"status": "archived"}))
    assert (await directory.get(unit.id)).status == "archived"


async def test_lease_repo_renew_compare_and_set_and_offboard(sessions) -> None:
    await _clean(sessions, "DELETE FROM credential_lease WHERE lease_id LIKE 'it-%'")
    repo = PgLeaseRepo(sessions)
    lease = CredentialLease(
        lease_id="it-lease-1",
        credential_id="it-cred",
        task_id="it-task",
        owner_uid="it-u1",
        host="git.example.com",
        scope={"repo": "org/repo"},
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=100),
        ttl_s=100,
        max_renews=3,
    )
    await repo.create(lease)
    with pytest.raises(Conflict):
        await repo.create(lease)

    renewed = lease.renewed(NOW + timedelta(seconds=60), 300)
    await repo.save(renewed)
    stored = await repo.get(lease.lease_id)
    assert stored.renew_count == 1 and stored.status is LeaseStatus.RENEWED
    with pytest.raises(Conflict):
        await repo.save(lease)  # stale renew_count

    assert [row.lease_id for row in await repo.by_task("it-task")] == ["it-lease-1"]
    assert [row.lease_id for row in await repo.by_owner("it-u1")] == ["it-lease-1"]
    assert [row.lease_id for row in await repo.by_credential("it-cred")] == [
        "it-lease-1"
    ]
    assert await repo.revoke_prefix(
        owner_uid="it-u1", host=None, reason="offboard", now=NOW
    ) >= 1
    assert (await repo.get("it-lease-1")).status is LeaseStatus.REVOKED

    expiring = lease.model_copy(
        update={
            "lease_id": "it-lease-2",
            "task_id": "it-task-2",
            "expires_at": NOW - timedelta(seconds=1),
        }
    )
    await repo.create(expiring)
    assert await repo.sweep_expired(NOW) >= 1
    assert (await repo.get("it-lease-2")).status is LeaseStatus.EXPIRED


async def test_sensitive_policy_round_trip(sessions) -> None:
    await _clean(
        sessions,
        "DELETE FROM sensitive_credential_policy WHERE credential_id LIKE 'it-%'",
    )
    repo = PgSensitivePolicyRepo(sessions)
    policy = SensitiveCredentialPolicy(
        credential_id="it-cred-policy",
        requires_approval=True,
        approver_roles=frozenset({"tenant-admin", "auditor"}),
        dual_approval=True,
        max_ttl_s=600,
    )
    await repo.save(policy)
    assert await repo.get(policy.credential_id) == policy
    updated = policy.model_copy(update={"requires_approval": False})
    await repo.save(updated)
    assert await repo.get(policy.credential_id) == updated


async def test_changeset_store_round_trip_and_stale_conflict(sessions) -> None:
    await _clean(
        sessions,
        "DELETE FROM changeset WHERE changeset_id LIKE 'it-%'",
        "DELETE FROM distribution_plan WHERE plan_id LIKE 'it-%'",
    )
    store = PgChangesetStore(sessions)
    target = ChangesetTarget(
        repo="org/service",
        base_branch="main",
        head_branch="tidal/task",
        change_hash="abcdef0123",
    )
    plan = DistributionPlan(
        plan_id="it-plan-1",
        task_id="it-task-cs",
        owner_uid="it-u1",
        targets=(target,),
        created_at=NOW,
        updated_at=NOW,
    )
    await store.save_plan(plan)
    assert await store.get_plan(plan.plan_id) == plan
    assert await store.plans_by_task(plan.task_id) == [plan]

    previewing = plan.transition("previewing", NOW + timedelta(seconds=1))
    await store.save_plan(previewing)
    with pytest.raises(Conflict):
        await store.save_plan(plan)

    changeset = Changeset(
        changeset_id="it-cs-1",
        plan_id=plan.plan_id,
        repo=target.repo,
        base_branch=target.base_branch,
        head_branch=target.head_branch,
        updated_at=NOW,
    )
    await store.save_changeset(changeset)
    assert await store.get_changeset(changeset.changeset_id) == changeset
    assert await store.changesets(plan.plan_id) == [changeset]
    assert changeset in await store.by_state(ChangesetState.PENDING)
    failed = changeset.transition(
        ChangesetState.FAILED, NOW + timedelta(seconds=1), error="boom"
    )
    await store.save_changeset(failed)
    assert (await store.get_changeset(changeset.changeset_id)).error == "boom"


async def test_audit_anchor_repo_round_trip(sessions) -> None:
    await _clean(sessions, "DELETE FROM audit_anchor WHERE anchor_id LIKE 'it-%'")
    repo = PgAuditAnchorRepo(sessions)
    day = date(2026, 11, 22)
    anchor = AuditAnchor(
        anchor_id="it-anchor-1",
        day=day,
        start_entry_id="e1",
        end_entry_id="e2",
        count=2,
        prev_root="0" * 64,
        root="a" * 64,
        signature="sig",
        key_ref="kms://it",
        signer_id="it-signer",
        created_at=NOW,
        deleted_payloads=(),
    )
    await repo.append_root(anchor)
    await repo.append_root(anchor)
    assert await repo.get(anchor.anchor_id) == anchor
    assert await repo.latest_anchor(day) == anchor
    assert await repo.latest_root(day) == "a" * 64
    assert await repo.all_anchors() >= [anchor]