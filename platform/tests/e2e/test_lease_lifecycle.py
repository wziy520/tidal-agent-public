"""E3 acceptance: lease issue -> renew -> offboarding bulk revoke."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.vault import (
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    TaskWindow,
    Vault,
)
from tidal.adapters.vault_lease import MemoryLeaseRepo
from tidal.distribution import CredentialPurpose
from tidal.errors import ForbiddenError
from tidal.lease import ApprovalService, LeaseService, LeaseStatus

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
KEY = b"\x66" * 32
SECRET = b"offboarding-secret"
SCOPE = {"repo": "org/repo", "branch": "main"}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def build(clock):
    audit = MemoryAuditRepo()
    repo = MemoryLeaseRepo()

    async def lookup(task_id: str):
        return TaskWindow(task_id, "u-1", NOW - timedelta(hours=1), NOW + timedelta(hours=2))

    leases = LeaseService(
        repo, task_window_lookup=lookup, audit=audit, clock=clock, max_ttl_s=3600
    )
    vault = Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lookup,
        leases=leases,
    )
    return vault, leases, repo, audit


async def test_task_use_renew_then_offboarding_revokes_everything():
    clock = Clock()
    vault, leases, repo, audit = build(clock)
    credential = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", SCOPE, SECRET, 3600
    )

    async with vault.use(credential.id, task_id="task-1", owner_uid="u-1") as secret:
        assert bytes(secret) == SECRET
    lease = (await repo.by_task("task-1"))[0]
    assert lease.status is LeaseStatus.ACTIVE

    clock.now = clock.now + timedelta(seconds=1900)
    async with vault.use(credential.id, task_id="task-1", owner_uid="u-1"):
        pass
    renewed = await repo.get(lease.lease_id)
    assert renewed.status is LeaseStatus.RENEWED
    assert renewed.renew_count == 1

    result = await vault.revoke_owner("u-1", reason="offboarding")
    assert result["leases"] == 1
    assert (await repo.get(lease.lease_id)).status is LeaseStatus.REVOKED
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="task-1", owner_uid="u-1"):
            raise AssertionError("must not yield after offboarding")

    entries, _ = await audit.query(None, 1, 100)
    actions = {entry.action for entry in entries}
    assert {
        "credential.lease_issued",
        "credential.lease_renewed",
        "credential.lease_revoke_prefix",
    } <= actions
    assert await audit.verify_chain()


async def test_approval_is_required_for_sensitive_credential():
    from tidal.adapters.vault_lease import MemoryApprovalPolicyRepo, MemoryApprovalRepo
    from tidal.lease import SensitiveCredentialPolicy

    clock = Clock()
    policies = MemoryApprovalPolicyRepo()
    approvals_repo = MemoryApprovalRepo()
    approvals = ApprovalService(
        policies, approvals_repo, clock=clock, approval_ttl_s=600
    )
    audit = MemoryAuditRepo()
    repo = MemoryLeaseRepo()

    async def lookup(task_id: str):
        return TaskWindow(task_id, "u-1", NOW - timedelta(hours=1), NOW + timedelta(hours=2))

    leases = LeaseService(
        repo,
        task_window_lookup=lookup,
        approvals=approvals,
        audit=audit,
        clock=clock,
    )
    vault = Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lookup,
        leases=leases,
    )
    credential = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", SCOPE, SECRET, 3600
    )
    await policies.save(
        SensitiveCredentialPolicy(credential_id=credential.id, requires_approval=True)
    )

    with pytest.raises(ForbiddenError) as exc:
        async with vault.use(credential.id, task_id="task-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    assert exc.value.code == "approval_required"

    # P1-1: an approval only authorises a lease up to the TTL the approver
    # reviewed, so request the policy's maximum (the Vault's default lease TTL).
    approval = await approvals.request(
        credential.id,
        task_id="task-1",
        owner_uid="u-1",
        reason="production migration",
        ttl_s=3600,
    )
    await approvals.approve(
        approval.approval_id, actor_uid="tenant-admin-1", roles={"tenant-admin"}
    )
    async with vault.use(credential.id, task_id="task-1", owner_uid="u-1") as secret:
        assert bytes(secret) == SECRET