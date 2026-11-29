"""Regression tests for lease/approval/vault findings in the domain audit."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import fakeredis.aioredis
import pytest

from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.vault import HostPolicy, LocalKMS, MemoryCredentialStore, TaskWindow, Vault
from tidal.adapters.vault_crypto import (
    JitTokenRecord,
    RedisJitTokenRegistry,
    scope_is_subset,
    validate_scope,
)
from tidal.adapters.vault_lease import (
    MemoryApprovalPolicyRepo,
    MemoryApprovalRepo,
    MemoryLeaseRepo,
)
from tidal.distribution import Credential, CredentialPurpose
from tidal.errors import Conflict, ForbiddenError, ValidationError
from tidal.lease import (
    ApprovalService,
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
KEY = b"\x66" * 32
SECRET = b"lease-secret"


def window_lookup(*, owner=OWNER, closes=3600, task_id=TASK):
    async def _lookup(requested: str):
        if requested != task_id:
            return None
        return TaskWindow(
            requested, owner, NOW - timedelta(hours=1), NOW + timedelta(seconds=closes)
        )

    return _lookup


def credential_lookup(scope: dict | None = None):
    async def _lookup(cred_id: str):
        if cred_id != CRED:
            return None
        return Credential(
            id=CRED,
            owner_uid=OWNER,
            purpose=CredentialPurpose.GIT_PUSH,
            host=HOST,
            scope=dict(SCOPE if scope is None else scope),
            expires_at=NOW + timedelta(hours=2),
            created_at=NOW - timedelta(hours=1),
        )

    return _lookup


def build_lease_service(clock, **kwargs) -> LeaseService:
    return LeaseService(
        MemoryLeaseRepo(),
        task_window_lookup=kwargs.pop("lookup", window_lookup()),
        credential_lookup=kwargs.pop("credentials", credential_lookup()),
        clock=clock.now,
        **kwargs,
    )


async def issue(service: LeaseService, *, ttl_s: int = 100, **overrides):
    return await service.issue(
        CRED,
        task_id=TASK,
        owner_uid=OWNER,
        ttl_s=ttl_s,
        host=HOST,
        scope=dict(SCOPE),
        **overrides,
    )


# --- P1-1: approval TTL bounds the lease ---------------------------------


async def test_lease_ttl_cannot_exceed_reviewed_approval_ttl(clock):
    policies = MemoryApprovalPolicyRepo()
    approvals = MemoryApprovalRepo()
    approval_service = ApprovalService(
        policies, approvals, clock=clock.now, approval_ttl_s=600
    )
    await policies.save(
        SensitiveCredentialPolicy(
            credential_id=CRED, requires_approval=True, max_ttl_s=3600
        )
    )
    approval = await approval_service.request(
        CRED, task_id=TASK, owner_uid=OWNER, reason="short", ttl_s=60
    )
    await approval_service.approve(
        approval.approval_id, actor_uid="admin-1", roles={"tenant-admin"}
    )
    with pytest.raises(ForbiddenError):
        await approval_service.require(
            CRED, task_id=TASK, owner_uid=OWNER, ttl_s=3600
        )
    granted = await approval_service.require(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=60
    )
    assert granted.approval_id == approval.approval_id


# --- P0-1/P2-3: strict lease CAS and shared revoke/renew lock -------------


async def test_memory_repo_cas_prevents_revoked_lease_resurrection(clock):
    service = build_lease_service(clock)
    lease = await issue(service)
    await service.revoke(lease.lease_id, reason="security", actor="sec")
    renewed = lease.renewed(clock.now(), lease.ttl_s)
    with pytest.raises(Conflict):
        await service.repo.save(renewed)
    stored = await service.repo.get(lease.lease_id)
    assert stored.status is LeaseStatus.REVOKED
    assert stored.revoked_at is not None


async def test_concurrent_revoke_and_renew_never_resurrect(clock):
    service = build_lease_service(clock)
    lease = await issue(service)
    await asyncio.gather(
        service.renew(lease.lease_id, now=clock.now()),
        service.revoke(lease.lease_id, reason="security", actor="sec"),
        return_exceptions=True,
    )
    stored = await service.repo.get(lease.lease_id)
    assert stored.status is LeaseStatus.REVOKED


# --- P1-4: ensure_active reissues after expiry / renewal budget -----------


async def test_ensure_active_reissues_after_expiry(clock):
    service = build_lease_service(clock, max_ttl_s=3600)
    first = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    clock.advance(seconds=200)
    second = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    assert second.lease_id != first.lease_id
    assert second.is_active(clock.now())


async def test_ensure_active_reissues_when_renew_budget_exhausted(clock):
    service = build_lease_service(clock, max_renews=0)
    first = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    clock.advance(seconds=60)  # past the 50% renewal threshold
    second = await service.ensure_active(
        CRED, task_id=TASK, owner_uid=OWNER, ttl_s=100, host=HOST, scope=dict(SCOPE)
    )
    assert second.lease_id != first.lease_id


# --- P2-2 / P2-17: issue enforces policy and credential binding ----------


async def test_issue_runs_policy_check(clock):
    class DenyAll:
        async def decide_credential_use(self, request):  # noqa: ARG002
            return {"allowed": False}

    service = build_lease_service(clock, policy=DenyAll())
    with pytest.raises(ForbiddenError) as exc:
        await issue(service)
    assert exc.value.code == "policy_denied"
    assert await service.repo.by_task(TASK) == []


async def test_issue_rejects_host_and_scope_mismatch(clock):
    service = build_lease_service(clock)
    with pytest.raises(ForbiddenError):
        await service.issue(
            CRED, task_id=TASK, owner_uid=OWNER, ttl_s=50, host="evil.example.com"
        )
    with pytest.raises(ForbiddenError) as exc:
        await service.issue(
            CRED,
            task_id=TASK,
            owner_uid=OWNER,
            ttl_s=50,
            host=HOST,
            scope={"repo": "other/repo", "branch": "main"},
        )
    assert exc.value.code == "policy_denied"


# --- P1-6: credential revoke cascades to leases and JIT tokens ------------


class FakeMinter:
    def __init__(self) -> None:
        self.revoked: list[str] = []

    async def exchange(self, *, host, scope, secret, ttl_s):  # noqa: ANN001
        return "jit-token-1"

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)


def build_vault(
    clock, *, registry=None, minter: FakeMinter | None = None
) -> tuple[Vault, MemoryLeaseRepo, FakeMinter]:
    audit = MemoryAuditRepo()
    lease_repo = MemoryLeaseRepo()
    leases = LeaseService(
        lease_repo, task_window_lookup=window_lookup(), clock=clock.now, max_ttl_s=3600
    )
    minter = minter or FakeMinter()
    vault = Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock.now,
        host_policy=HostPolicy(entries=(HOST,), require=True),
        task_window_lookup=window_lookup(),
        token_minter=minter,
        leases=leases,
        token_registry=registry,
    )
    return vault, lease_repo, minter


async def test_credential_revoke_cascades_to_leases_and_jit_tokens(clock):
    vault, lease_repo, minter = build_vault(clock)
    credential = await vault.register(
        OWNER, CredentialPurpose.GIT_PUSH, HOST, SCOPE, SECRET, 3600
    )
    async with vault.use(credential.id, task_id=TASK, owner_uid=OWNER):
        pass
    await vault.mint_jit_token(credential.id, task_id=TASK, scope={}, ttl_s=60)
    assert minter.revoked == []

    await vault.revoke(credential.id, OWNER)

    leases = await lease_repo.by_task(TASK)
    assert leases and all(item.status is LeaseStatus.REVOKED for item in leases)
    assert minter.revoked == ["jit-token-1"]
    assert await vault.revoke_jit_tokens(TASK) == 0


# --- P2-8: JIT token registry survives a new Vault instance ---------------


async def test_redis_registry_is_shared_across_vault_instances(clock):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        registry = RedisJitTokenRegistry(redis)
        first, _, minter = build_vault(clock, registry=registry)
        credential = await first.register(
            OWNER, CredentialPurpose.GIT_PUSH, HOST, SCOPE, SECRET, 3600
        )
        await first.mint_jit_token(credential.id, task_id=TASK, scope={}, ttl_s=60)

        second, _, _ = build_vault(clock, registry=registry, minter=minter)
        # Fresh Vault (simulated restart) still finds and revokes the token.
        assert len(await registry.by_task(TASK)) == 1
        assert await second.revoke_jit_tokens(TASK) == 1
        assert minter.revoked == ["jit-token-1"]
        assert await registry.by_task(TASK) == []
    finally:
        await redis.aclose()


async def test_registry_records_credential_binding() -> None:
    from tidal.adapters.vault_crypto import MemoryJitTokenRegistry

    memory = MemoryJitTokenRegistry()
    record = JitTokenRecord(
        token="tok",
        task_id="t",
        owner_uid="u",
        credential_id="c",
        expires_at=NOW,
        record_id="r-1",
    )
    await memory.add(record)
    assert await memory.by_credential("c") == [record]
    assert await memory.owner_tasks("u") == ["t"]
    await memory.remove(record)
    assert await memory.by_task("t") == []


# --- P2-9/P2-10: host policy and scope validation ------------------------


def test_host_policy_defaults_to_deny_all() -> None:
    assert HostPolicy().is_allowed("u-1", HOST) is False
    assert HostPolicy(require=False).is_allowed("u-1", HOST) is True
    assert HostPolicy(entries=(HOST,)).is_allowed("u-1", HOST) is True


def test_validate_scope_rejects_secrets_and_wildcard_repos() -> None:
    with pytest.raises(ValidationError):
        validate_scope(
            CredentialPurpose.GIT_PUSH,
            {"repo": "org/repo", "branch": "main", "token": "x"},
        )
    with pytest.raises(ValidationError):
        validate_scope(
            CredentialPurpose.GIT_PUSH,
            {"repo": "org/repo", "branch": "main", "repos": ["*"]},
        )
    with pytest.raises(ValidationError):
        validate_scope(
            CredentialPurpose.GIT_PUSH,
            {"repo": "org/repo", "branch": "main", "repos": ["org/*"]},
        )
    validate_scope(
        CredentialPurpose.GIT_PUSH,
        {"repo": "org/repo", "branch": "main", "repos": ["org/a", "org/b"]},
    )


def test_scope_subset_uses_strict_types() -> None:
    assert scope_is_subset({"repo": "org/a"}, {"repo": "org/a", "branch": "main"})
    assert scope_is_subset(True, True)
    assert not scope_is_subset(True, 1)
    assert not scope_is_subset(1, 1.0)
    assert not scope_is_subset({"repo": "org/a"}, {"repo": "org/b"})


# --- P3-3: expiry is not revocation --------------------------------------


async def test_expired_transition_sets_expired_at_only(clock):
    service = build_lease_service(clock)
    lease = await issue(service)
    expired = lease.expired(clock.now())
    assert expired.status is LeaseStatus.EXPIRED
    assert expired.expired_at == clock.now()
    assert expired.revoked_at is None
    assert expired.revoke_reason is None