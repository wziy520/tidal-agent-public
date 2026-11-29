"""Identity lifecycle saga: onboarding, transfer, offboarding and orphans."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from services.identity_sync.saga import (
    LifecycleEvent,
    LifecycleEventKind,
    LifecycleSaga,
    SagaStatus,
)
from services.identity_sync.token_revoker import TokenRevoker
from tests.conftest import FIXED_NOW
from tidal.errors import Conflict, NotFound, ValidationError
from tidal.org import DataLevel, Membership, ProjectGrant

NOW = FIXED_NOW


class FakeDirectory:
    def __init__(self) -> None:
        self.memberships: dict[str, Membership] = {}
        self.grants: dict[tuple[str, str], ProjectGrant] = {}
        self.saves = 0
        self.revocations: list[tuple[str, frozenset[str]]] = []

    async def get_membership(self, uid: str) -> Membership | None:
        return self.memberships.get(uid)

    async def save_membership(self, membership: Membership) -> None:
        self.saves += 1
        self.memberships[membership.uid] = membership

    async def list_memberships(self) -> list[Membership]:
        return list(self.memberships.values())

    async def save_grant(self, grant: ProjectGrant) -> None:
        self.grants[(grant.uid, grant.project_id)] = grant

    async def revoke_grants(
        self, uid: str, keep_projects: frozenset[str], actor: str
    ) -> int:
        self.revocations.append((uid, keep_projects))
        stale = [
            key
            for key in self.grants
            if key[0] == uid and key[1] not in keep_projects
        ]
        for key in stale:
            del self.grants[key]
        return len(stale)


class FakeWorkloads:
    def __init__(self) -> None:
        self.cancelled: list[tuple[str, str]] = []
        self.snapshots: list[str] = []
        self.reassigned: list[str] = []

    async def cancel_tasks(self, uid: str, *, reason: str) -> int:
        self.cancelled.append((uid, reason))
        return 1

    async def snapshot_volumes(self, uid: str) -> str | None:
        self.snapshots.append(uid)
        return f"s3://snapshots/{uid}"

    async def reassign_owner(self, uid: str, *, actor: str) -> int:
        self.reassigned.append(uid)
        return 1


class FakeLeaseRevoker:
    def __init__(self, leases: int = 3, fail: bool = False) -> None:
        self.leases = leases
        self.fail = fail
        self.calls: list[dict] = []

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
    ) -> int:
        self.calls.append(
            {"owner_uid": owner_uid, "host": host, "reason": reason, "now": now}
        )
        if self.fail:
            raise RuntimeError("lease store unavailable")
        return self.leases


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    async def append(
        self,
        *,
        action: str,
        actor: str,
        target: str,
        payload: dict[str, object],
        ts: datetime,
    ) -> None:
        self.entries.append(
            {
                "action": action,
                "actor": actor,
                "target": target,
                "payload": payload,
                "ts": ts,
            }
        )


def _grant(uid: str = "u-1", project_id: str = "p-1") -> ProjectGrant:
    return ProjectGrant(
        uid=uid,
        project_id=project_id,
        role="contributor",
        data_levels=frozenset({DataLevel.L2}),
        need_to_know=False,
        sponsor="sponsor",
        expires_at=NOW + timedelta(days=30),
    )


def _saga(*, leases: int = 3, fail: bool = False):
    directory = FakeDirectory()
    workloads = FakeWorkloads()
    audit = FakeAudit()
    lease_revoker = FakeLeaseRevoker(leases=leases, fail=fail)
    revoker = TokenRevoker(lease_revoker)
    saga = LifecycleSaga(directory, revoker, workloads, audit)
    return saga, directory, workloads, audit, revoker, lease_revoker


def _onboard(event_id: str = "evt-1") -> LifecycleEvent:
    return LifecycleEvent(
        event_id=event_id,
        kind=LifecycleEventKind.ONBOARD,
        uid="u-1",
        occurred_at=NOW,
        org_unit_id="dept-1",
        title="engineer",
        grants=(_grant(),),
    )


@pytest.mark.asyncio
async def test_onboard__creates_membership_and_is_idempotent():
    saga, directory, _, audit, _, _ = _saga()
    first = await saga.handle(_onboard())
    assert first.status is SagaStatus.COMPLETED
    assert "membership.created" in first.steps
    assert directory.memberships["u-1"].org_unit_id == "dept-1"
    assert ("u-1", "p-1") in directory.grants
    assert audit.entries[-1]["action"] == "identity.onboard"
    saves = directory.saves
    replay = await saga.handle(_onboard())
    assert replay.status is SagaStatus.REPLAYED
    assert directory.saves == saves


@pytest.mark.asyncio
async def test_onboard__existing_membership_is_not_duplicated():
    saga, directory, _, _, _, _ = _saga()
    existing = Membership(
        uid="u-1",
        org_unit_id="dept-1",
        valid_from=NOW - timedelta(days=1),
    )
    directory.memberships["u-1"] = existing
    result = await saga.handle(_onboard("evt-2"))
    assert "membership.existing" in result.steps
    assert directory.saves == 0


@pytest.mark.asyncio
async def test_onboard__requires_org_unit_for_new_member():
    saga, _, _, _, _, _ = _saga()
    event = LifecycleEvent(
        event_id="evt-x",
        kind=LifecycleEventKind.ONBOARD,
        uid="u-new",
        occurred_at=NOW,
    )
    with pytest.raises(ValidationError):
        await saga.handle(event)


@pytest.mark.asyncio
async def test_transfer__updates_org_and_revokes_stale_grants():
    saga, directory, _, _, _, _ = _saga()
    await saga.handle(_onboard())
    await directory.save_grant(_grant(project_id="p-old"))
    event = LifecycleEvent(
        event_id="evt-transfer",
        kind=LifecycleEventKind.TRANSFER,
        uid="u-1",
        occurred_at=NOW,
        org_unit_id="dept-2",
        title="senior",
        project_ids=frozenset({"p-1"}),
        grants=(_grant(project_id="p-new"),),
    )
    result = await saga.handle(event)
    assert result.grants_revoked == 1
    assert directory.memberships["u-1"].org_unit_id == "dept-2"
    assert ("u-1", "p-old") not in directory.grants
    assert ("u-1", "p-new") in directory.grants


@pytest.mark.asyncio
async def test_transfer__missing_or_terminated_rejected():
    saga, directory, _, _, _, _ = _saga()
    event = LifecycleEvent(
        event_id="evt-t",
        kind=LifecycleEventKind.TRANSFER,
        uid="ghost",
        occurred_at=NOW,
        org_unit_id="dept-2",
    )
    with pytest.raises(NotFound):
        await saga.handle(event)
    directory.memberships["u-1"] = Membership(
        uid="u-1",
        org_unit_id="dept-1",
        valid_from=NOW - timedelta(days=1),
        status="terminated",
    )
    with pytest.raises(Conflict):
        await saga.handle(event.model_copy(update={"uid": "u-1"}))


@pytest.mark.asyncio
async def test_offboard__revokes_everything_within_window():
    saga, directory, workloads, audit, revoker, lease_revoker = _saga(leases=4)
    await saga.handle(_onboard())
    event = LifecycleEvent(
        event_id="evt-off",
        kind=LifecycleEventKind.OFFBOARD,
        uid="u-1",
        occurred_at=NOW,
        reason="resignation",
    )
    result = await saga.handle(event)
    assert directory.memberships["u-1"].status == "terminated"
    assert directory.grants == {}
    assert revoker.is_revoked("u-1")
    assert revoker.revoked_at("u-1") == NOW
    assert lease_revoker.calls[0]["owner_uid"] == "u-1"
    assert lease_revoker.calls[0]["reason"] == "resignation"
    assert result.leases_revoked == 4
    assert workloads.cancelled == [("u-1", "resignation")]
    assert workloads.reassigned == ["u-1"]
    assert result.steps[-1] == "owner.reassigned"
    assert audit.entries[-1]["action"] == "identity.offboard"
    replay = await saga.handle(event)
    assert replay.status is SagaStatus.REPLAYED
    assert len(lease_revoker.calls) == 1


@pytest.mark.asyncio
async def test_offboard__revokes_tokens_even_if_lease_sweep_fails():
    saga, _, _, _, revoker, _ = _saga(fail=True)
    event = LifecycleEvent(
        event_id="evt-off-fail",
        kind=LifecycleEventKind.OFFBOARD,
        uid="u-1",
        occurred_at=NOW,
    )
    with pytest.raises(RuntimeError):
        await saga.handle(event)
    assert revoker.is_revoked("u-1")


@pytest.mark.asyncio
async def test_leave__suspends_and_keeps_grants():
    saga, directory, _, _, revoker, _ = _saga(leases=2)
    await saga.handle(_onboard())
    event = LifecycleEvent(
        event_id="evt-leave",
        kind=LifecycleEventKind.LEAVE,
        uid="u-1",
        occurred_at=NOW,
    )
    result = await saga.handle(event)
    assert directory.memberships["u-1"].status == "suspended"
    assert ("u-1", "p-1") in directory.grants
    assert revoker.is_revoked("u-1")
    assert result.leases_revoked == 2


@pytest.mark.asyncio
async def test_reconcile_orphans__offboards_unknown_active_memberships():
    saga, directory, _, _, revoker, _ = _saga()
    directory.memberships["u-live"] = Membership(
        uid="u-live", org_unit_id="dept-1", valid_from=NOW - timedelta(days=1)
    )
    directory.memberships["u-orphan"] = Membership(
        uid="u-orphan", org_unit_id="dept-1", valid_from=NOW - timedelta(days=1)
    )
    directory.memberships["u-gone"] = Membership(
        uid="u-gone",
        org_unit_id="dept-1",
        valid_from=NOW - timedelta(days=1),
        status="terminated",
    )
    results = await saga.reconcile_orphans(frozenset({"u-live"}), now=NOW)
    assert len(results) == 1
    assert results[0].uid == "u-orphan"
    assert results[0].event_id == "orphan:u-orphan:2026-11-20"
    assert revoker.is_revoked("u-orphan")
    assert not revoker.is_revoked("u-live")


@pytest.mark.asyncio
async def test_token_revoker__idempotent_and_naive_clock_rejected():
    revoker = TokenRevoker(FakeLeaseRevoker(leases=1))
    first = await revoker.revoke_prefix("u-1", reason="offboard", now=NOW)
    second = await revoker.revoke_prefix("u-1", reason="offboard", now=NOW)
    assert first.already_revoked is False
    assert second.already_revoked is True
    assert second.leases_revoked == 1
    with pytest.raises(ValueError):
        await revoker.revoke_prefix("u-2", reason="x", now=datetime(2026, 1, 1))