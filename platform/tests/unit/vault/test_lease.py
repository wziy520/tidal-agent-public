"""E3-T5/T6/T7: credential leases, renewal, revocation and approval (RED first)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.vault_crypto import TaskWindow
from tidal.adapters.vault_lease import (
    MemoryApprovalPolicyRepo,
    MemoryApprovalRepo,
    MemoryLeaseRepo,
)
from tidal.distribution import Credential, CredentialPurpose
from tidal.errors import ForbiddenError, ValidationError
from tidal.lease import (
    ApprovalService,
    CredentialApproval,
    CredentialLease,
    LeaseService,
    LeaseStatus,
    SensitiveCredentialPolicy,
)

from .conftest import NOW

CRED = "cred-1"
TASK = "task-1"
OWNER = "u-1"
HOST = "git.example.com"
SCOPE = {"repo": "org/repo", "branch": "feature/*"}


def window_lookup(*, owner=OWNER, closes=3600, task_id=TASK, present=True):
    async def _lookup(requested: str):
        if not present or requested != task_id:
            return None
        return TaskWindow(
            requested, owner, NOW - timedelta(hours=1), NOW + timedelta(seconds=closes)
        )

    return _lookup


def credential_lookup(*, status="active", expires_in=7200):
    class Lookup:
        def __init__(self) -> None:
            self.status = status

        async def __call__(self, cred_id: str):
            if cred_id != CRED:
                return None
            return Credential(
                id=CRED,
                owner_uid=OWNER,
                purpose=CredentialPurpose.GIT_PUSH,
                host=HOST,
                scope=dict(SCOPE),
                status=self.status,
                expires_at=NOW + timedelta(seconds=expires_in),
                created_at=NOW - timedelta(hours=2),
            )

    return Lookup()


def any_window(*, owner=OWNER, closes=3600):
    async def _lookup(requested: str):
        return TaskWindow(requested, owner, NOW - timedelta(hours=1), NOW + timedelta(seconds=closes))

    return _lookup


class FakePolicy:
    def __init__(self, allowed: bool = True, error: Exception | None = None) -> None:
        self.allowed = allowed
        self.error = error
        self.requests: list[object] = []

    async def decide_credential_use(self, request):  # noqa: ANN001
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return {"allowed": self.allowed, "reason": "test"}


class RecordingRevocations:
    def __init__(self) -> None:
        self.prefixes: list[str] = []

    async def revoke_prefix_marker(self, prefix: str) -> None:
        self.prefixes.append(prefix)

    async def is_prefix_revoked(self, prefix: str) -> bool:
        return prefix in self.prefixes


def build_service(
    *,
    clock,
    ttl_s: int = 100,
    max_renews: int = 3,
    max_ttl_s: int = 86_400,
    policy=None,
    approvals=None,
    audit=None,
    revocations=None,
    lookup=None,
    credentials=None,
):
    return LeaseService(
        MemoryLeaseRepo(),
        task_window_lookup=lookup if lookup is not None else window_lookup(),
        credential_lookup=credentials if credentials is not None else credential_lookup(),
        policy=policy,
        approvals=approvals,
        audit=audit,
        revocation_list=revocations,
        clock=clock.now,
        max_renews=max_renews,
        max_ttl_s=max_ttl_s,
    )


async def issue(service, *, ttl_s=100, owner=OWNER, task=TASK, cred=CRED):
    return await service.issue(
        cred,
        task_id=task,
        owner_uid=owner,
        ttl_s=ttl_s,
        host=HOST,
        scope=dict(SCOPE),
    )


# --- model ---------------------------------------------------------------


def test_lease_ttl_half_life_and_renewal_is_immutable():
    lease = CredentialLease(
        lease_id="l-1",
        credential_id=CRED,
        task_id=TASK,
        owner_uid=OWNER,
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=100),
        ttl_s=100,
    )
    assert lease.is_active(NOW + timedelta(seconds=49)) is True
    assert lease.needs_renewal(NOW + timedelta(seconds=49)) is False
    assert lease.needs_renewal(NOW + timedelta(seconds=50)) is True

    renewed = lease.renewed(NOW + timedelta(seconds=60), 50)
    assert lease.renew_count == 0
    assert renewed.renew_count == 1
    assert renewed.status is LeaseStatus.RENEWED
    assert renewed.expires_at == NOW + timedelta(seconds=110)
    assert renewed.is_active(NOW + timedelta(seconds=100)) is True


def test_lease_terminal_transitions_and_max_renews():
    lease = CredentialLease(
        lease_id="l-1",
        credential_id=CRED,
        task_id=TASK,
        owner_uid=OWNER,
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=100),
        ttl_s=100,
        max_renews=1,
    )
    renewed = lease.renewed(NOW + timedelta(seconds=10), 100)
    with pytest.raises(ValidationError):
        renewed.renewed(NOW + timedelta(seconds=20), 100)

    revoked = renewed.revoked(NOW + timedelta(seconds=30), "task_done")
    assert revoked.status is LeaseStatus.REVOKED
    assert revoked.revoke_reason == "task_done"
    with pytest.raises(ValidationError):
        revoked.renewed(NOW + timedelta(seconds=40), 100)
    assert revoked.is_active(NOW) is False


def test_lease_model_is_frozen():
    lease = CredentialLease(
        lease_id="l-1",
        credential_id=CRED,
        task_id=TASK,
        owner_uid=OWNER,
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=100),
        ttl_s=100,
    )
    with pytest.raises(PydanticValidationError):
        lease.status = LeaseStatus.REVOKED


# --- issuance and renewal ------------------------------------------------


async def test_issue_caps_ttl_by_window_and_max(clock):
    service = build_service(clock=clock, max_ttl_s=60)
    lease = await issue(service, ttl_s=1000)
    assert lease.ttl_s == 60  # max_ttl_s wins over the window (3600s) and request
    assert lease.expires_at == NOW + timedelta(seconds=60)
    assert lease.owner_uid == OWNER
    assert lease.credential_id == CRED


async def test_issue_caps_ttl_by_task_window(clock):
    service = build_service(clock=clock, lookup=window_lookup(closes=30))
    lease = await issue(service, ttl_s=1000)
    assert lease.ttl_s == 30


async def test_issue_writes_audit(clock):
    audit = MemoryAuditRepo()
    service = build_service(clock=clock, audit=audit)
    lease = await issue(service)
    entries, total = await audit.query(None, 1, 100)
    assert total == 1
    assert entries[0].action == "credential.lease_issued"
    assert entries[0].payload["lease_id"] == lease.lease_id


async def test_issue_rejects_revoked_owner_prefix(clock):
    revocations = RecordingRevocations()
    await revocations.revoke_prefix_marker(f"owner:{OWNER}")
    service = build_service(clock=clock, revocations=revocations)
    with pytest.raises(ForbiddenError) as exc:
        await issue(service)
    assert exc.value.code == "lease_revoked"


async def test_renew_requires_active_task_window(clock):
    lookup = window_lookup(closes=40)
    service = build_service(clock=clock, lookup=lookup)
    lease = await issue(service, ttl_s=40)
    clock.advance(seconds=60)
    with pytest.raises(ForbiddenError) as exc:
        await service.renew(lease.lease_id, now=clock.now())
    assert exc.value.code == "lease_revoked"
    stored = await service.repo.get(lease.lease_id)
    assert stored.status is LeaseStatus.REVOKED


async def test_renew_rechecks_credential_status(clock):
    credentials = credential_lookup()
    service = build_service(clock=clock, credentials=credentials)
    lease = await issue(service)
    credentials.status = "revoked"
    with pytest.raises(ForbiddenError) as exc:
        await service.renew(lease.lease_id, now=clock.now())
    assert exc.value.code == "lease_revoked"


async def test_renew_denied_by_policy_revokes_lease(clock):
    policy = FakePolicy(allowed=True)
    service = build_service(clock=clock, policy=policy)
    lease = await issue(service)
    assert len(policy.requests) == 1  # P2-2: issue also runs PEP-3
    policy.allowed = False
    with pytest.raises(ForbiddenError) as exc:
        await service.renew(lease.lease_id, now=clock.now())
    assert exc.value.code == "policy_denied"
    stored = await service.repo.get(lease.lease_id)
    assert stored.status is LeaseStatus.REVOKED
    assert stored.revoke_reason == "policy_denied"
    assert len(policy.requests) == 2


async def test_concurrent_renew_race_never_exceeds_max_renews(clock):
    service = build_service(clock=clock, max_renews=1)
    lease = await issue(service)

    results = await asyncio.gather(
        service.renew(lease.lease_id, now=clock.now()),
        service.renew(lease.lease_id, now=clock.now()),
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, CredentialLease)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    stored = await service.repo.get(lease.lease_id)
    assert stored.renew_count == 1


async def test_validate_use_checks_task_and_owner(clock):
    service = build_service(clock=clock)
    lease = await issue(service)
    with pytest.raises(ForbiddenError):
        await service.validate(lease.lease_id, task_id="other", owner_uid=OWNER)
    with pytest.raises(ForbiddenError):
        await service.validate(lease.lease_id, task_id=TASK, owner_uid="u-2")
    assert (await service.validate(lease.lease_id, task_id=TASK, owner_uid=OWNER)).is_active(
        clock.now()
    )


# --- revocation ----------------------------------------------------------


async def test_revoke_prefix_owner_and_revocation_marker(clock):
    repo = MemoryLeaseRepo()
    revocations = RecordingRevocations()
    service = LeaseService(repo, clock=clock.now, revocation_list=revocations)
    first = await service.issue(CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100)
    second = await service.issue(CRED, task_id="task-2", owner_uid=OWNER, ttl_s=100)
    other = await service.issue(CRED, task_id="task-3", owner_uid="u-9", ttl_s=100)

    count = await service.revoke_prefix(owner_uid=OWNER, reason="offboarding", actor="hr")
    assert count == 2
    assert (await repo.get(first.lease_id)).status is LeaseStatus.REVOKED
    assert (await repo.get(second.lease_id)).status is LeaseStatus.REVOKED
    assert (await repo.get(other.lease_id)).status is LeaseStatus.ACTIVE
    assert f"owner:{OWNER}" in revocations.prefixes
    with pytest.raises(ForbiddenError):
        await service.validate(first.lease_id, task_id=TASK, owner_uid=OWNER)


async def test_revoke_prefix_host(clock):
    service = build_service(clock=clock)
    await issue(service)
    assert await service.revoke_prefix(host=HOST, reason="host_compromise", actor="sec") == 1


async def test_revoke_prefix_requires_a_filter(clock):
    service = build_service(clock=clock)
    with pytest.raises(ValidationError):
        await service.revoke_prefix(reason="oops", actor="sec")


async def test_revoke_task_and_sweep_expired(clock):
    service = build_service(clock=clock, lookup=any_window())
    lease = await issue(service, ttl_s=10)
    assert await service.revoke_task(TASK, reason="task_finished", actor="runner") == 1
    assert (await service.repo.get(lease.lease_id)).status is LeaseStatus.REVOKED

    other = await issue(service, ttl_s=10, task="task-9")
    clock.advance(seconds=20)
    assert await service.sweep_expired(clock.now()) == 1
    assert (await service.repo.get(other.lease_id)).status is LeaseStatus.EXPIRED


async def test_ensure_active_reuses_renews_and_rejects_terminal(clock):
    service = build_service(clock=clock)
    lease = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    same = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    assert same.lease_id == lease.lease_id

    clock.advance(seconds=60)
    renewed = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    assert renewed.lease_id == lease.lease_id
    assert renewed.renew_count == 1

    await service.revoke(lease.lease_id, reason="security", actor="sec")
    with pytest.raises(ForbiddenError) as exc:
        await service.ensure_active(
            CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
        )
    assert exc.value.code == "lease_revoked"


# --- approvals -----------------------------------------------------------


def build_approvals(clock, *, dual=False, max_ttl_s=3600, roles=frozenset({"tenant-admin"})):
    policies = MemoryApprovalPolicyRepo()
    approvals = MemoryApprovalRepo()
    audit = MemoryAuditRepo()
    service = ApprovalService(
        policies, approvals, audit=audit, clock=clock.now, approval_ttl_s=600
    )
    policy = SensitiveCredentialPolicy(
        credential_id=CRED,
        requires_approval=True,
        approver_roles=roles,
        dual_approval=dual,
        max_ttl_s=max_ttl_s,
    )
    return service, policies, approvals, audit, policy


async def test_sensitive_policy_rejects_oversized_ttl(clock):
    service, policies, _, _, policy = build_approvals(clock, max_ttl_s=120)
    await policies.save(policy)
    approval = await service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="prod hotfix", ttl_s=120
    )
    assert approval.status.value == "pending"
    with pytest.raises(ValidationError):
        await service.request(
            CRED, task_id=TASK, owner_uid=OWNER, reason="prod hotfix", ttl_s=121
        )


async def test_approval_required_before_issue_and_single_use(clock):
    approvals_service, policies, _, audit, policy = build_approvals(clock)
    await policies.save(policy)
    lease_service = build_service(clock=clock, approvals=approvals_service)

    with pytest.raises(ForbiddenError) as exc:
        await issue(lease_service)
    assert exc.value.code == "approval_required"

    approval = await approvals_service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="prod hotfix", ttl_s=60
    )
    with pytest.raises(ForbiddenError):
        await issue(lease_service)  # still pending

    approved = await approvals_service.approve(
        approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
    )
    assert approved.status.value == "approved"
    # P1-1: the lease TTL may not exceed the TTL the approver reviewed (60s).
    lease = await issue(lease_service, ttl_s=60)
    assert lease.approval_ids == (approval.approval_id,)
    consumed = await approvals_service.repo.get(approval.approval_id)
    assert consumed.consumed_by_lease_id == lease.lease_id

    with pytest.raises(ForbiddenError):
        await issue(lease_service)  # one approval, one lease

    entries, _ = await audit.query(None, 1, 100)
    actions = {entry.action for entry in entries}
    assert {"credential.approval_requested", "credential.approval_granted"} <= actions


async def test_approval_role_self_and_dual_checks(clock):
    service, policies, _, _, policy = build_approvals(clock, dual=True)
    await policies.save(policy)
    approval = await service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="L4", ttl_s=60
    )
    with pytest.raises(ForbiddenError):
        await service.approve(approval.approval_id, actor_uid="admin-1", roles={"employee"})
    with pytest.raises(ForbiddenError):
        await service.approve(approval.approval_id, actor_uid=OWNER, roles={"tenant-admin"})

    first = await service.approve(
        approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
    )
    assert first.status.value == "pending"
    with pytest.raises(ForbiddenError):
        await service.approve(
            approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
        )
    second = await service.approve(
        approval.approval_id, actor_uid="admin-2", roles={"tenant-admin"}
    )
    assert second.status.value == "approved"
    assert len(second.approvals) == 2


async def test_approval_timeout_expires_and_denies(clock):
    service, policies, _, _, policy = build_approvals(clock)
    await policies.save(policy)
    approval = await service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="slow", ttl_s=60
    )
    clock.advance(seconds=601)
    assert await service.sweep_expired(clock.now()) == 1
    expired = await service.repo.get(approval.approval_id)
    assert expired.status.value == "expired"
    with pytest.raises(ForbiddenError) as exc:
        await service.require(CRED, task_id=TASK, owner_uid=OWNER, ttl_s=60)
    assert exc.value.code == "approval_required"


async def test_approval_is_bound_to_task(clock):
    service, policies, _, _, policy = build_approvals(clock)
    await policies.save(policy)
    approval = await service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="one task", ttl_s=60
    )
    await service.approve(approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"})
    with pytest.raises(ForbiddenError):
        await service.require(CRED, task_id="task-2", owner_uid=OWNER, ttl_s=60)


def test_approval_model_is_frozen_and_requires_reason():
    approval = CredentialApproval(
        approval_id="a-1",
        credential_id=CRED,
        task_id=TASK,
        owner_uid=OWNER,
        reason="needed",
        requested_ttl_s=60,
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=60),
    )
    with pytest.raises(PydanticValidationError):
        approval.status = "approved"
    with pytest.raises((PydanticValidationError, ValueError)):
        CredentialApproval(
            approval_id="a-2",
            credential_id=CRED,
            task_id=TASK,
            owner_uid=OWNER,
            reason="",
            requested_ttl_s=60,
            created_at=NOW,
            expires_at=NOW + timedelta(seconds=60),
        )

async def test_revocation_list_markers_are_shared_and_versioned():
    import fakeredis.aioredis

    from tidal.adapters.redisx import RevocationList

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        revocations = RevocationList(redis)
        assert await revocations.is_prefix_revoked("owner:u-1") is False
        await revocations.revoke_prefix_marker("owner:u-1")
        await revocations.revoke_id("lease-1")
        assert await revocations.is_prefix_revoked("owner:u-1") is True
        assert await revocations.is_id_revoked("lease-1") is True
        assert (await revocations.version()) == 0
    finally:
        await redis.aclose()


async def test_lease_service_accepts_e1_policy_decide_signature(clock):
    class E1Decision:
        allowed = True

    class DecideClient:
        def __init__(self) -> None:
            self.requests: list[object] = []

        async def decide(self, request):  # noqa: ANN001
            self.requests.append(request)
            return E1Decision()

    policy = DecideClient()
    service = build_service(clock=clock, policy=policy)
    lease = await issue(service)
    renewed = await service.renew(lease.lease_id, now=clock.now())
    assert renewed.renew_count == 1
    request = policy.requests[0]
    assert request.operation == "credential.use"
    assert request.resource.kind == "credential"
    assert request.action.tool == HOST
