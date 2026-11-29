"""E3 lease/approval validation edges (fail-closed branches)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.adapters.vault_lease import (
    MemoryApprovalPolicyRepo,
    MemoryApprovalRepo,
    MemoryLeaseRepo,
)
from tidal.errors import ForbiddenError, NotFound, ValidationError
from tidal.lease import (
    ApprovalService,
    ApprovalStatus,
    CredentialApproval,
    CredentialLease,
    LeaseService,
    LeaseStatus,
    SensitiveCredentialPolicy,
    decide_credential_use,
    decision_allowed,
)

from .conftest import NOW


def lease(**overrides) -> CredentialLease:
    data = {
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


def test_lease_validation_and_idempotent_transitions():
    with pytest.raises(ValidationError):
        lease().renewed(None, 10)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        lease().revoked(NOW, "")
    already = lease(status=LeaseStatus.REVOKED, revoked_at=NOW, revoke_reason="x")
    assert already.revoked(NOW, "again") is already
    expired = lease(status=LeaseStatus.EXPIRED)
    assert expired.expired(NOW) is expired
    assert lease().needs_renewal(NOW + timedelta(seconds=100)) is False
    with pytest.raises(PydanticValidationError):
        lease(ttl_s=0)
    with pytest.raises(ValidationError):
        lease().renewed(NOW, 0)


async def test_policy_and_approval_model_validation():
    with pytest.raises(PydanticValidationError):
        SensitiveCredentialPolicy(credential_id="c-1", approver_roles=frozenset())
    approval = CredentialApproval(
        approval_id="a-1",
        credential_id="c-1",
        task_id="t-1",
        owner_uid="u-1",
        reason="r",
        requested_ttl_s=10,
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=10),
    )
    assert approval.is_satisfied(NOW, dual=False) is False
    approved = approval.model_copy(update={"status": ApprovalStatus.APPROVED})
    assert approved.is_satisfied(NOW, dual=False) is True
    assert approved.is_satisfied(NOW, dual=True) is False

    assert decision_allowed(True) is True
    assert decision_allowed({"allowed": True}) is True
    assert decision_allowed(object()) is False

    class NoDecision:
        pass

    with pytest.raises(ValidationError):
        await decide_credential_use(NoDecision(), _request())


def _request():
    from tidal.lease import CredentialUseRequest

    return CredentialUseRequest(
        credential_id="c-1", task_id="t-1", owner_uid="u-1", host="git.example.com"
    )


@pytest.mark.asyncio
async def test_service_constructor_and_missing_resource_errors():
    with pytest.raises(ValidationError):
        LeaseService(MemoryLeaseRepo(), max_renews=-1)
    with pytest.raises(ValidationError):
        LeaseService(MemoryLeaseRepo(), renew_threshold=0)
    with pytest.raises(ValidationError):
        LeaseService(MemoryLeaseRepo(), max_ttl_s=0)

    service = LeaseService(MemoryLeaseRepo(), clock=lambda: NOW)
    with pytest.raises(NotFound):
        await service.renew("missing", now=NOW)
    with pytest.raises(NotFound):
        await service.revoke("missing", reason="x", actor="a")
    with pytest.raises(NotFound):
        await service.validate("missing", task_id="t-1", owner_uid="u-1")
    with pytest.raises(ValidationError):
        await service.revoke_prefix(reason="x", actor="a")


@pytest.mark.asyncio
async def test_issue_denies_unknown_task_and_inactive_credential():
    async def unknown_task(_task_id):
        return None

    service = LeaseService(MemoryLeaseRepo(), task_window_lookup=unknown_task, clock=lambda: NOW)
    with pytest.raises(ForbiddenError) as exc:
        await service.issue("c-1", task_id="t-1", owner_uid="u-1", ttl_s=10)
    assert exc.value.code == "lease_revoked"

    async def inactive(_cred_id):
        return None

    service = LeaseService(
        MemoryLeaseRepo(), credential_lookup=inactive, clock=lambda: NOW
    )
    with pytest.raises(ForbiddenError):
        await service.issue("c-1", task_id="t-1", owner_uid="u-1", ttl_s=10)


@pytest.mark.asyncio
async def test_revocation_backend_failure_is_fail_closed():
    class BrokenRevocations:
        async def revoke_prefix_marker(self, prefix):  # noqa: ARG002
            return None

        async def is_prefix_revoked(self, prefix):  # noqa: ARG002
            raise ConnectionError("down")

    service = LeaseService(
        MemoryLeaseRepo(),
        revocation_list=BrokenRevocations(),
        clock=lambda: NOW,
    )
    with pytest.raises(ForbiddenError) as exc:
        await service.issue("c-1", task_id="t-1", owner_uid="u-1", ttl_s=10)
    assert exc.value.code == "lease_revoked"


@pytest.mark.asyncio
async def test_ensure_active_rejects_revoked_lease_and_lists():
    service = LeaseService(MemoryLeaseRepo(), clock=lambda: NOW)
    issued = await service.issue("c-1", task_id="t-1", owner_uid="u-1", ttl_s=100)
    assert await service.active_for_owner("u-1") == [issued]
    assert await service.list_for_credential("c-1") == [issued]
    await service.revoke(issued.lease_id, reason="security", actor="sec")
    with pytest.raises(ForbiddenError):
        await service.ensure_active(
            "c-1", task_id="t-1", owner_uid="u-1", ttl_s=100, now=NOW
        )


@pytest.mark.asyncio
async def test_approval_reject_and_non_pending():
    policies = MemoryApprovalPolicyRepo()
    repo = MemoryApprovalRepo()
    service = ApprovalService(policies, repo, clock=lambda: NOW)
    await policies.save(SensitiveCredentialPolicy(credential_id="c-1", requires_approval=True))
    approval = await service.request(
        "c-1", task_id="t-1", owner_uid="u-1", reason="r", ttl_s=60
    )
    with pytest.raises(ForbiddenError):
        await service.reject(
            approval.approval_id, actor_uid="admin-1", roles={"employee"}
        )
    rejected = await service.reject(
        approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
    )
    assert rejected.status is ApprovalStatus.REJECTED
    with pytest.raises(ValidationError):
        await service.reject(
            approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
        )
    with pytest.raises(NotFound):
        await service.approve("missing", actor_uid="a", roles={"tenant-admin"})
    with pytest.raises(ValidationError):
        await service.request(
            "c-1", task_id="t-1", owner_uid="u-1", reason="", ttl_s=60
        )
    with pytest.raises(ValidationError):
        await service.request(
            "c-1", task_id="t-1", owner_uid="u-1", reason="r", ttl_s=0
        )

def test_revoke_requires_aware_time():
    with pytest.raises(ValidationError):
        lease().revoked(datetime(2026, 11, 22, 12, 0), "x")  # noqa: DTZ001


async def test_approval_constructor_and_no_policy_paths():
    policies = MemoryApprovalPolicyRepo()
    repo = MemoryApprovalRepo()
    with pytest.raises(ValidationError):
        ApprovalService(policies, repo, approval_ttl_s=0)
    with pytest.raises(ValidationError):
        ApprovalService(policies, repo, approval_ttl_s=True)  # type: ignore[arg-type]

    service = ApprovalService(policies, repo, clock=lambda: NOW)
    assert await service.policy_for("c-1") is None
    assert (
        await service.request("c-1", task_id="t", owner_uid="u", reason="r", ttl_s=1)
        is None
    )
    assert await service.require("c-1", task_id="t", owner_uid="u", ttl_s=1) is None

    approval = CredentialApproval(
        approval_id="a-direct",
        credential_id="c-1",
        task_id="t",
        owner_uid="u",
        reason="r",
        requested_ttl_s=1,
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=10),
    )
    await repo.create(approval)
    with pytest.raises(ForbiddenError):
        await service.approve("a-direct", actor_uid="admin", roles={"tenant-admin"})


async def test_approval_pending_expiry_inside_approve():
    policies = MemoryApprovalPolicyRepo()
    repo = MemoryApprovalRepo()
    service = ApprovalService(policies, repo, clock=lambda: NOW)
    await policies.save(SensitiveCredentialPolicy(credential_id="c-1", requires_approval=True))
    approval = await service.request(
        "c-1", task_id="t", owner_uid="u", reason="r", ttl_s=60
    )
    later = NOW + timedelta(seconds=1000)
    with pytest.raises(ForbiddenError):
        await service.approve(
            approval.approval_id,
            actor_uid="admin",
            roles={"tenant-admin"},
            now=later,
        )
    stored = await repo.get(approval.approval_id)
    assert stored.status is ApprovalStatus.EXPIRED


async def test_require_rejects_oversized_ttl():
    policies = MemoryApprovalPolicyRepo()
    repo = MemoryApprovalRepo()
    service = ApprovalService(policies, repo, clock=lambda: NOW)
    await policies.save(
        SensitiveCredentialPolicy(
            credential_id="c-1", requires_approval=True, max_ttl_s=60
        )
    )
    with pytest.raises(ValidationError):
        await service.require("c-1", task_id="t", owner_uid="u", ttl_s=61)


async def test_issue_window_mismatch_closed_and_invalid_ttl():
    async def wrong_owner(task_id):
        from tidal.adapters.vault_crypto import TaskWindow

        return TaskWindow(task_id, "other", NOW - timedelta(hours=1), NOW + timedelta(hours=1))

    service = LeaseService(MemoryLeaseRepo(), task_window_lookup=wrong_owner, clock=lambda: NOW)
    with pytest.raises(ForbiddenError):
        await service.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=10)

    async def closed(task_id):
        from tidal.adapters.vault_crypto import TaskWindow

        return TaskWindow(task_id, "u-1", NOW - timedelta(hours=2), NOW - timedelta(hours=1))

    closed_service = LeaseService(
        MemoryLeaseRepo(), task_window_lookup=closed, clock=lambda: NOW
    )
    with pytest.raises(ForbiddenError):
        await closed_service.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=10)

    plain = LeaseService(MemoryLeaseRepo(), clock=lambda: NOW)
    with pytest.raises(ValidationError):
        await plain.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=True)  # type: ignore[arg-type]
    with pytest.raises(ForbiddenError):
        await plain.issue(
            "c-1",
            task_id="t",
            owner_uid="u-1",
            ttl_s=10,
            window_closes_at=NOW - timedelta(seconds=1),
        )


async def test_renew_revokes_on_window_owner_mismatch_and_missing_credential(clock):
    from tidal.adapters.vault_crypto import TaskWindow
    from tidal.distribution import Credential, CredentialPurpose

    class MutableWindow:
        owner = "u-1"

        async def __call__(self, task_id):
            return TaskWindow(
                task_id, self.owner, NOW - timedelta(hours=1), NOW + timedelta(hours=1)
            )

    window = MutableWindow()
    repo = MemoryLeaseRepo()
    service = LeaseService(repo, clock=clock.now, task_window_lookup=window)
    issued = await service.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=100)
    window.owner = "other"
    with pytest.raises(ForbiddenError):
        await service.renew(issued.lease_id, now=clock.now())
    assert (await repo.get(issued.lease_id)).revoke_reason == "task_owner_mismatch"

    class MutableCredential:
        value = Credential(
            id="c-1",
            owner_uid="u-1",
            purpose=CredentialPurpose.GIT_PUSH,
            host="git.example.com",
            created_at=NOW,
        )

        async def __call__(self, credential_id):  # noqa: ARG002
            return self.value

    credential = MutableCredential()
    repo = MemoryLeaseRepo()
    service = LeaseService(repo, clock=clock.now, credential_lookup=credential)
    issued = await service.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=100)
    credential.value = None
    with pytest.raises(ForbiddenError):
        await service.renew(issued.lease_id, now=clock.now())
    assert (await repo.get(issued.lease_id)).revoke_reason == "credential_inactive"


async def test_renew_policy_exception_revokes(clock):
    class FlakyPolicy:
        failing = False

        async def decide_credential_use(self, request):  # noqa: ARG002
            if FlakyPolicy.failing:
                raise RuntimeError("pdp down")
            return {"allowed": True}

    service = LeaseService(
        MemoryLeaseRepo(), clock=clock.now, policy=FlakyPolicy()
    )
    issued = await service.issue("c-1", task_id="t", owner_uid="u-1", ttl_s=100)
    FlakyPolicy.failing = True
    with pytest.raises(ForbiddenError) as exc:
        await service.renew(issued.lease_id, now=clock.now())
    assert exc.value.code == "policy_denied"
