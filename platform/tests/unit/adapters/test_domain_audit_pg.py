"""Regression tests for PG persistence findings in the domain audit."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import FIXED_NOW, make_task, make_tenant
from tests.unit.adapters.test_pg_repos_fake import FakeResult, FakeSession
from tidal.adapters import pg, pg_lease
from tidal.adapters.pg_anchor import PgAuditAnchorRepo, _same_content
from tidal.adapters.pg_convert import task_from_mapping, tenant_from_mapping
from tidal.adapters.pg_schema import TaskRow, TenantRow
from tidal.errors import Conflict, ValidationError
from tidal.lease import CredentialLease, LeaseStatus
from tidal.models import TaskType, TenantQuota
from tidal.org import DataLevel
from tidal.statemachine import TaskState

NOW = FIXED_NOW


# --- P0-2: tenant governance/quota persistence ---------------------------


def test_tenant_conversion_preserves_governance_and_extended_quota() -> None:
    tenant = make_tenant(
        kind="org_unit",
        org_unit_id="bu-1",
        bu="bu-auto",
        data_domain="battery",
        sovereignty_profile="airgap_b",
        quota=TenantQuota(
            max_concurrent=50,
            daily_cpu_hours=100.0,
            daily_tokens=1_000_000,
            weight=2.0,
            storage_gb=12.5,
            mcp_calls_per_day=7,
            egress_gb=3.0,
        ),
    )
    values = pg.tenant_to_values(tenant)
    restored = tenant_from_mapping(values)
    assert restored == tenant
    assert restored.org_unit_id == "bu-1"
    assert restored.bu == "bu-auto"
    assert restored.data_domain == "battery"
    assert restored.sovereignty_profile == "airgap_b"
    assert restored.quota.storage_gb == 12.5
    assert restored.quota.mcp_calls_per_day == 7
    assert restored.quota.egress_gb == 3.0


def test_tenant_mapping_tolerates_legacy_rows_without_new_columns() -> None:
    tenant = make_tenant()
    legacy = {
        key: value
        for key, value in pg.tenant_to_values(tenant).items()
        if key
        not in {
            "storage_gb",
            "mcp_calls_per_day",
            "egress_gb",
            "org_unit_id",
            "bu",
            "data_domain",
            "sovereignty_profile",
        }
    }
    restored = tenant_from_mapping(legacy)
    assert restored.quota.storage_gb == 0.0
    assert restored.org_unit_id is None


def test_tenants_schema_accepts_org_unit_kind() -> None:
    constraints = " ".join(
        str(item.sqltext) for item in TenantRow.__table__.constraints
        if hasattr(item, "sqltext")
    )
    assert "org_unit" in constraints
    columns = set(TenantRow.__table__.columns.keys())
    assert {
        "org_unit_id",
        "bu",
        "data_domain",
        "sovereignty_profile",
        "storage_gb",
        "mcp_calls_per_day",
        "egress_gb",
    } <= columns


async def test_tenant_save_translates_integrity_error_to_conflict() -> None:
    repo = pg.PgTenantRepo(None)  # type: ignore[arg-type]

    class BrokenSession(FakeSession):
        async def execute(self, statement, params=None):  # noqa: ANN001, ARG002
            raise IntegrityError("stmt", {}, Exception("ck_tenants_kind"))

    with pytest.raises(Conflict):
        await repo.save(make_tenant(kind="org_unit"), session=BrokenSession())


# --- P0-3: task ABAC persistence -----------------------------------------


def test_task_conversion_preserves_abac_fields() -> None:
    task = make_task(
        org_unit_id="bu-1",
        project_id="p-1",
        data_level=DataLevel.L3,
        zone="Z2",
        state=TaskState.QUEUED,
    )
    values = pg.task_to_values(task)
    assert values["data_level"] == "L3"
    restored = task_from_mapping(values)
    assert restored == task
    assert restored.org_unit_id == "bu-1"
    assert restored.project_id == "p-1"
    assert restored.data_level is DataLevel.L3
    assert restored.zone == "Z2"


def test_tasks_schema_has_abac_columns_and_checks() -> None:
    columns = set(TaskRow.__table__.columns.keys())
    assert {"org_unit_id", "project_id", "data_level", "zone"} <= columns
    constraints = {item.name for item in TaskRow.__table__.constraints}
    assert {"ck_tasks_data_level", "ck_tasks_zone"} <= constraints


def test_task_upsert_uses_database_clock() -> None:
    import asyncio

    repo = pg.PgTaskRepo(None)  # type: ignore[arg-type]
    session = FakeSession(results=[FakeResult(rows=[("id",)])])
    asyncio.run(repo.save(make_task(), session=session))
    sql = str(session.executed[0][0])
    assert "now()" in sql
    assert "updated_at" in sql


# --- P1-5 was covered above; P0-1: lease CAS -----------------------------


def _lease(**overrides: Any) -> CredentialLease:
    data: dict[str, Any] = {
        "lease_id": "l-1",
        "credential_id": "c-1",
        "task_id": "t-1",
        "owner_uid": "u-1",
        "issued_at": NOW,
        "expires_at": NOW + timedelta(seconds=100),
        "ttl_s": 100,
    }
    data.update(overrides)
    return CredentialLease(**data)


async def test_pg_lease_save_renew_is_cas_on_status_and_renew_count() -> None:
    repo = pg_lease.PgLeaseRepo(None)  # type: ignore[arg-type]
    renewed = _lease(
        status=LeaseStatus.RENEWED,
        renew_count=2,
        expires_at=NOW + timedelta(seconds=200),
    )
    session = FakeSession(results=[FakeResult(rowcount=0)])
    with pytest.raises(Conflict):
        await repo.save(renewed, session=session)
    sql = str(session.executed[0][0])
    assert "credential_lease.status IN" in sql
    assert "credential_lease.renew_count" in sql

    success = FakeSession(results=[FakeResult(rowcount=1)])
    await repo.save(renewed, session=success)
    assert "renew_count" in str(success.executed[0][0])


async def test_pg_lease_revoke_is_unconditional_and_wins() -> None:
    repo = pg_lease.PgLeaseRepo(None)  # type: ignore[arg-type]
    revoked = _lease(status=LeaseStatus.REVOKED, revoke_reason="security")
    session = FakeSession(results=[FakeResult(rowcount=1)])
    await repo.save(revoked, session=session)
    sql = str(session.executed[0][0])
    assert "status IN" not in sql  # no active-state guard on revocation


async def test_pg_lease_save_expired_is_idempotent_after_revoke() -> None:
    repo = pg_lease.PgLeaseRepo(None)  # type: ignore[arg-type]

    class ExpireSession(FakeSession):
        async def execute(self, statement, params=None):  # noqa: ANN001
            self.executed.append((statement, params))
            if len(self.executed) == 1:
                return FakeResult(rowcount=0)
            return FakeResult(rows=[pg_lease._values(
                _lease(status=LeaseStatus.REVOKED, revoke_reason="security")
            )])

    await repo.save(_lease(status=LeaseStatus.EXPIRED, expired_at=NOW), session=ExpireSession())


async def test_pg_lease_revoke_by_credential_sql() -> None:
    repo = pg_lease.PgLeaseRepo(None)  # type: ignore[arg-type]
    session = FakeSession(results=[FakeResult(rowcount=3)])
    count = await repo.revoke_by_credential(
        "c-1", reason="credential_revoked", now=NOW, session=session
    )
    assert count == 3
    sql = str(session.executed[0][0])
    assert "credential_id" in sql and "revoked" in sql


# --- P2-1 / P3-8: queue SQL fairness and tenant position -----------------


def test_dequeue_heads_orders_after_lateral() -> None:
    sql = str(pg.DEQUEUE_HEADS_SQL)
    lateral = sql.index("LATERAL")
    order = sql.index("ORDER BY h.priority DESC")
    assert order > lateral


async def test_pg_queue_tenant_position() -> None:
    repo = pg.PgQueueRepo(None)  # type: ignore[arg-type]
    session = FakeSession(scalars=[2])
    assert await repo.tenant_position("t-1", session=session) == 2
    assert "me.tenant_id" in str(session.scalar_calls[0])


async def test_memory_queue_tenant_position() -> None:
    from tests.conftest import make_entry
    from tidal.adapters.memory import MemoryQueueRepo

    queue = MemoryQueueRepo(clock=lambda: NOW)
    await queue.enqueue(make_entry(task_id="a", tenant_id="t1", enqueue_seq=1))
    await queue.enqueue(make_entry(task_id="b", tenant_id="t1", enqueue_seq=2))
    await queue.enqueue(make_entry(task_id="c", tenant_id="t2", enqueue_seq=3))
    assert await queue.tenant_position("a") == 1
    assert await queue.tenant_position("b") == 2
    assert await queue.tenant_position("c") == 1
    assert await queue.tenant_position("missing") == 0


# --- P2-7: anchor idempotency ignores created_at and survives savepoints --


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class AnchorSession(FakeSession):
    def begin_nested(self) -> _Nested:
        return _Nested()


def _anchor(*, created_at=NOW, root="a" * 64):
    from services.apiserver.audit_anchor import AuditAnchor

    return AuditAnchor(
        anchor_id="a-1",
        day=NOW.date(),
        start_entry_id="e-1",
        end_entry_id="e-2",
        count=2,
        prev_root="b" * 64,
        root=root,
        signature="sig",
        key_ref="kms://key",
        signer_id="signer",
        created_at=created_at,
        deleted_payloads=(),
    )


async def test_anchor_replay_with_different_created_at_is_idempotent() -> None:
    repo = PgAuditAnchorRepo(None)  # type: ignore[arg-type]
    existing = _anchor(created_at=NOW + timedelta(seconds=1))
    session = AnchorSession(
        results=[
            IntegrityError("stmt", {}, Exception("dup")),
            FakeResult(rows=[pg_anchor_values(existing)]),
        ]
    )
    await repo.append_root(_anchor(), session=session)


async def test_anchor_conflicting_content_still_fails() -> None:
    from services.apiserver.audit_anchor import AuditIntegrityError

    repo = PgAuditAnchorRepo(None)  # type: ignore[arg-type]
    session = AnchorSession(
        results=[
            IntegrityError("stmt", {}, Exception("dup")),
            FakeResult(rows=[pg_anchor_values(_anchor(root="c" * 64))]),
        ]
    )
    with pytest.raises(AuditIntegrityError):
        await repo.append_root(_anchor(), session=session)


def pg_anchor_values(anchor) -> dict:  # noqa: ANN001
    return {
        "anchor_id": anchor.anchor_id,
        "day": anchor.day,
        "start_entry_id": anchor.start_entry_id,
        "end_entry_id": anchor.end_entry_id,
        "count": anchor.count,
        "prev_root": anchor.prev_root,
        "root": anchor.root,
        "signature": anchor.signature,
        "key_ref": anchor.key_ref,
        "signer_id": anchor.signer_id,
        "created_at": anchor.created_at,
        "deleted_payloads": list(anchor.deleted_payloads),
    }


def test_anchor_same_content_helper_ignores_created_at() -> None:
    assert _same_content(_anchor(), _anchor(created_at=NOW + timedelta(minutes=1)))
    assert not _same_content(_anchor(), _anchor(root="d" * 64))


# --- Workflow / model persistence smoke ----------------------------------


def test_task_type_enum_in_task_values_is_plain_text() -> None:
    task = make_task(task_type=TaskType.DATA)
    values = pg.task_to_values(task)
    assert isinstance(values["task_type"], str)
    assert isinstance(values["state"], str)


def test_validate_page_still_enforced() -> None:
    with pytest.raises(ValidationError):
        pg.validate_page(0, 10)


# --- P2-4: changeset optimistic lock rejects equal timestamps -------------


async def test_pg_changeset_upsert_uses_strict_timestamp_guard() -> None:
    from tidal.adapters.pg_changeset import PgChangesetStore
    from tidal.changeset import DistributionPlan

    store = PgChangesetStore(None)  # type: ignore[arg-type]
    plan = DistributionPlan(
        plan_id="p-1",
        task_id="t-1",
        owner_uid="u-1",
        targets=(
            _changeset_target(),
        ),
        created_at=NOW,
        updated_at=NOW,
    )
    session = FakeSession(scalars=["p-1"])
    await store.save_plan(plan, session=session)
    sql = str(session.scalar_calls[0])
    assert "distribution_plan.updated_at <" in sql
    assert "distribution_plan.updated_at <=" not in sql


def _changeset_target():
    from tidal.changeset import ChangesetTarget

    return ChangesetTarget(
        repo="org/repo",
        base_branch="main",
        head_branch="tidal/feature",
        change_hash="a" * 16,
    )