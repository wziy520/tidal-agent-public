"""E3: vault.use integrates ABAC policy and credential leases (RED first)."""

from __future__ import annotations

from datetime import timedelta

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
from tidal.lease import LeaseService, LeaseStatus

from .conftest import NOW

KEY = b"\x55" * 32
SECRET = b"lease-secret"
SCOPE = {"repo": "org/repo", "branch": "feature/*"}
OWNER = "u-1"
TASK = "t-1"


class FakePolicy:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[object] = []

    async def decide_credential_use(self, request):  # noqa: ANN001
        self.calls.append(request)
        return {"allowed": self.allowed}


class FakeMinter:
    def __init__(self) -> None:
        self.revoked: list[str] = []

    async def exchange(self, *, host, scope, secret, ttl_s):  # noqa: ANN001
        return "jit-token"

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)


def lookup(*, owner=OWNER, closes=3600, task_id=TASK):
    async def _lookup(requested: str):
        if requested != task_id:
            return None
        return TaskWindow(
            requested, owner, NOW - timedelta(hours=1), NOW + timedelta(seconds=closes)
        )

    return _lookup


def build(clock, *, policy=None, minter=None, window=None):
    audit = MemoryAuditRepo()
    lease_repo = MemoryLeaseRepo()
    leases = LeaseService(
        lease_repo,
        task_window_lookup=window or lookup(),
        audit=audit,
        clock=clock.now,
        max_ttl_s=3600,
    )
    vault = Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock.now,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=window or lookup(),
        token_minter=minter,
        policy_client=policy,
        leases=leases,
    )
    return vault, lease_repo, audit


async def register(vault, *, owner=OWNER):
    return await vault.register(
        owner, CredentialPurpose.GIT_PUSH, "git.example.com", SCOPE, SECRET, 3600
    )


async def test_policy_denial_happens_before_decryption_and_lease(clock):
    policy = FakePolicy(allowed=False)
    vault, lease_repo, audit = build(clock, policy=policy)
    credential = await register(vault)

    with pytest.raises(ForbiddenError) as exc:
        async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
            raise AssertionError("must not yield")
    assert exc.value.code == "policy_denied"
    assert len(policy.calls) == 1
    stored = await vault.list(OWNER)
    assert stored[0].status == "active"
    assert await lease_repo.by_task(TASK) == []

    entries, _ = await audit.query(None, 1, 100)
    denial = next(entry for entry in entries if entry.action == "credential.denied")
    assert denial.payload["reason"] == "policy_denied"


async def test_use_issues_lease_and_renews_at_half_life(clock):
    policy = FakePolicy()
    vault, lease_repo, _ = build(clock, policy=policy)
    credential = await register(vault)

    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER) as secret:
        assert bytes(secret) == SECRET
    leases = await lease_repo.by_task(TASK)
    assert len(leases) == 1
    lease = leases[0]
    assert lease.credential_id == credential.id
    assert lease.owner_uid == OWNER
    assert lease.ttl_s == 3600

    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    assert len(await lease_repo.by_task(TASK)) == 1

    clock.advance(seconds=1801)
    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    renewed = await lease_repo.get(lease.lease_id)
    assert renewed.renew_count == 1
    assert renewed.status is LeaseStatus.RENEWED
    assert len(policy.calls) == 3


async def test_task_end_revokes_lease(clock):
    vault, lease_repo, _ = build(clock)
    credential = await register(vault)
    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    lease = (await lease_repo.by_task(TASK))[0]
    await vault.revoke_jit_tokens(TASK)
    assert (await lease_repo.get(lease.lease_id)).status is LeaseStatus.REVOKED


async def test_revoke_owner_revokes_all_jit_and_leases(clock):
    minter = FakeMinter()
    vault, lease_repo, _ = build(clock, minter=minter)
    credential = await register(vault)
    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    await vault.mint_jit_token(credential.id, task_id=TASK, scope={}, ttl_s=60)

    result = await vault.revoke_owner(OWNER, reason="offboarding")
    assert result["jit_tokens"] == 1
    assert result["leases"] == 1
    assert minter.revoked == ["jit-token"]
    lease = (await lease_repo.by_task(TASK))[0]
    assert (await lease_repo.get(lease.lease_id)).status is LeaseStatus.REVOKED


async def test_outside_window_auto_revoke_also_revokes_lease(clock):
    vault, lease_repo, _ = build(clock, window=lookup(closes=60))
    credential = await register(vault)
    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    lease = (await lease_repo.by_task(TASK))[0]

    clock.advance(seconds=120)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
            raise AssertionError("must not yield")
    assert (await lease_repo.get(lease.lease_id)).status is LeaseStatus.REVOKED