"""T3: credential registration, metadata listing, revocation and audit."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.vault import (
    DEFAULT_CREDENTIAL_TTL_S,
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    TaskWindow,
    Vault,
)
from tidal.distribution import CredentialPurpose
from tidal.errors import ForbiddenError, NotFound, ValidationError

from .conftest import NOW

KEY = b"\x22" * 32
GIT_SCOPE = {"repo": "org/repo", "branch": "feature/*"}


def build_vault(*, audit=None, policy=None, admins=frozenset({"admin-1"})):
    return Vault(
        LocalKMS(KEY),
        audit=audit if audit is not None else MemoryAuditRepo(),
        host_policy=policy
        if policy is not None
        else HostPolicy(entries=("git.example.com", ".corp.example.com"), require=True),
        platform_admins=admins,
        clock=lambda: NOW,
    )


@pytest.mark.asyncio
async def test_register_returns_metadata_only_and_store_holds_ciphertext():
    store = MemoryCredentialStore()
    audit = MemoryAuditRepo()
    vault = Vault(
        LocalKMS(KEY),
        store=store,
        audit=audit,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        clock=lambda: NOW,
    )
    credential = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"token-1", 3600
    )
    assert credential.owner_uid == "u-1"
    assert credential.purpose is CredentialPurpose.GIT_PUSH
    assert credential.status == "active"
    assert credential.ciphertext == b""
    assert credential.dek_wrapped == b""
    stored = await store.get(credential.id)
    assert stored is not None and stored.ciphertext
    assert b"token-1" not in stored.ciphertext
    assert "token-1" not in repr(stored)
    assert await audit.verify_chain()


@pytest.mark.asyncio
async def test_register_default_ttl_and_purpose_validation():
    vault = build_vault()
    credential = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x"
    )
    assert credential.expires_at == NOW + timedelta(seconds=DEFAULT_CREDENTIAL_TTL_S)
    with pytest.raises(ValidationError):
        await vault.register("u-1", "unknown", "git.example.com", GIT_SCOPE, b"x", 60)


@pytest.mark.asyncio
async def test_register_rejects_invalid_inputs():
    vault = build_vault()
    cases = [
        ("", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x", 60),
        ("u-1", CredentialPurpose.GIT_PUSH, "https://git.example.com", GIT_SCOPE, b"x", 60),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", {"repo": "r"}, b"x", 60),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"", 60),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x", 0),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x", -1),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x", 10**9),
        ("u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"x" * 70_000, 60),
    ]
    for case in cases:
        with pytest.raises(ValidationError):
            await vault.register(*case)


@pytest.mark.asyncio
async def test_host_allowlist_blocks_unregistered_and_self_built_hosts():
    policy = HostPolicy(
        entries=("git.example.com", ".corp.example.com"),
        per_owner={"u-1": ("dept.git.example.net",)},
        require=True,
    )
    vault = build_vault(policy=policy)
    ok = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "API.CORP.example.com.", GIT_SCOPE, b"x", 60
    )
    assert ok.host == "api.corp.example.com"
    ok2 = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "dept.git.example.net", GIT_SCOPE, b"x", 60
    )
    assert ok2.host == "dept.git.example.net"
    with pytest.raises(ValidationError):
        await vault.register(
            "u-1", CredentialPurpose.GIT_PUSH, "evil.example.org", GIT_SCOPE, b"x", 60
        )
    with pytest.raises(ValidationError):
        await vault.register(
            "u-2", CredentialPurpose.GIT_PUSH, "dept.git.example.net", GIT_SCOPE, b"x", 60
        )


@pytest.mark.asyncio
async def test_list_is_owner_scoped_and_never_returns_ciphertext():
    vault = build_vault()
    a = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"a", 60
    )
    await vault.register(
        "u-2", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"b", 60
    )
    listed = await vault.list("u-1")
    assert [cred.id for cred in listed] == [a.id]
    assert all(cred.ciphertext == b"" and cred.dek_wrapped == b"" for cred in listed)


@pytest.mark.asyncio
async def test_revoke_owner_and_platform_admin_are_allowed():
    audit = MemoryAuditRepo()
    vault = build_vault(audit=audit)
    owner_cred = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"a", 60
    )
    admin_cred = await vault.register(
        "u-2", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"b", 60
    )
    await vault.revoke(owner_cred.id, "u-1")
    await vault.revoke(admin_cred.id, "admin-1")
    statuses = {cred.id: cred.status for cred in await vault.list("u-1") + await vault.list("u-2")}
    assert statuses == {owner_cred.id: "revoked", admin_cred.id: "revoked"}
    assert await audit.verify_chain()


@pytest.mark.asyncio
async def test_revoke_by_non_owner_is_forbidden_and_audited():
    audit = MemoryAuditRepo()
    vault = build_vault(audit=audit)
    credential = await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"a", 60
    )
    with pytest.raises(ForbiddenError):
        await vault.revoke(credential.id, "u-2")
    listed = await vault.list("u-1")
    assert listed[0].status == "active"
    entries, _ = await audit.query(None, 1, 100)
    assert any(entry.action == "credential.denied" for entry in entries)
    assert await audit.verify_chain()


@pytest.mark.asyncio
async def test_revoke_unknown_credential_is_not_found():
    vault = build_vault()
    with pytest.raises(NotFound):
        await vault.revoke("missing", "u-1")


@pytest.mark.asyncio
async def test_secret_never_appears_in_logs_or_audit(caplog):
    caplog.set_level(logging.DEBUG)
    audit = MemoryAuditRepo()
    vault = build_vault(audit=audit)
    await vault.register(
        "u-1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE, b"top-secret-value", 60
    )
    entries, _ = await audit.query(None, 1, 100)
    dumped = repr(entries)
    assert "top-secret-value" not in caplog.text
    assert "top-secret-value" not in dumped


@pytest.mark.asyncio
async def test_window_helpers():
    from tidal.adapters.vault import window_from_task
    from tidal.models import Task, TaskType

    base = dict(
        id="t" * 32,
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_DEV,
        title="t",
        created_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(hours=2),
    )
    running = Task(**base, started_at=NOW - timedelta(hours=1), deadline=NOW + timedelta(hours=1))
    window = window_from_task(running, grace_s=3600)
    assert isinstance(window, TaskWindow)
    assert window.starts_at == NOW - timedelta(hours=1)
    assert window.closes_at == NOW + timedelta(hours=2)

    finished = Task(**base, started_at=NOW - timedelta(hours=1), finished_at=NOW)
    window = window_from_task(finished, grace_s=60)
    assert window.closes_at == NOW + timedelta(seconds=60)

    open_ended = Task(**base)
    assert window_from_task(open_ended).closes_at is None
    assert window_from_task(open_ended).starts_at == NOW - timedelta(hours=2)

    assert TaskWindow("t", "u", NOW, NOW + timedelta(seconds=1)).contains(NOW)
    assert not TaskWindow("t", "u", NOW, NOW).contains(NOW)
    assert not TaskWindow("t", "u", NOW, None).contains(NOW - timedelta(seconds=1))