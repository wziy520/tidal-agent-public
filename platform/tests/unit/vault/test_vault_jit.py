"""T5: JIT token minting (scope narrowing, TTL bounds, revocation, audit)."""

from __future__ import annotations

import logging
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
from tidal.distribution import CredentialPurpose
from tidal.errors import ForbiddenError, UpstreamError, ValidationError

from .conftest import NOW

KEY = b"\x44" * 32
SECRET = b"exchange-me"
SCOPE = {
    "repo": "org/repo",
    "branch": "feature/*",
    "scopes": ["read_repository", "write_repository"],
}


class FakeMinter:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.revoked: list[str] = []
        self.fail = fail

    async def exchange(self, *, host, scope, secret, ttl_s):  # noqa: ANN001
        if self.fail:
            raise UpstreamError("token endpoint down")
        self.calls.append(
            {"host": host, "scope": dict(scope), "secret": bytes(secret), "ttl_s": ttl_s}
        )
        return "jit-token-abc"

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)


def lookup(*, owner="u-1", closes=3600, task_id="t-1"):
    async def _lookup(requested: str):
        if requested != task_id:
            return None
        return TaskWindow(
            requested, owner, NOW - timedelta(hours=1), NOW + timedelta(seconds=closes)
        )

    return _lookup


def build_vault(*, minter=None, audit=None, clock=None, metrics=None, alerts=None, closes=3600):
    return Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit if audit is not None else MemoryAuditRepo(),
        clock=clock.now if clock is not None else (lambda: NOW),
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lookup(closes=closes),
        token_minter=minter,
        metrics=metrics,
        alert=alerts,
    )


async def register(vault, *, owner="u-1", ttl=3600):
    return await vault.register(
        owner, CredentialPurpose.GIT_PUSH, "git.example.com", SCOPE, SECRET, ttl
    )


@pytest.mark.asyncio
async def test_mint_uses_narrowed_scope_and_returns_token(metrics):
    minter = FakeMinter()
    vault = build_vault(minter=minter, metrics=metrics)
    credential = await register(vault)
    token = await vault.mint_jit_token(
        credential.id,
        task_id="t-1",
        scope={"repo": "org/repo", "scopes": ["read_repository"]},
        ttl_s=600,
    )
    assert token == "jit-token-abc"
    call = minter.calls[0]
    assert call["host"] == "git.example.com"
    assert call["scope"] == {"repo": "org/repo", "scopes": ["read_repository"]}
    assert call["secret"] == SECRET
    assert call["ttl_s"] == 600
    assert ("jit_mint", "allowed") in metrics.events


@pytest.mark.asyncio
async def test_mint_caps_ttl_to_remaining_task_window():
    minter = FakeMinter()
    vault = build_vault(minter=minter, closes=60)
    credential = await register(vault)
    await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=600)
    assert minter.calls[0]["ttl_s"] == 60


@pytest.mark.asyncio
async def test_mint_caps_ttl_to_credential_expiry():
    minter = FakeMinter()
    vault = build_vault(minter=minter, closes=3600)
    credential = await register(vault, ttl=30)
    await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=600)
    assert minter.calls[0]["ttl_s"] == 30


@pytest.mark.asyncio
async def test_mint_rejects_scope_escalation(metrics, alerts):
    minter = FakeMinter()
    vault = build_vault(minter=minter, metrics=metrics, alerts=alerts)
    credential = await register(vault)
    for requested in (
        {"repo": "other/repo"},
        {"scopes": ["admin"]},
        {"repo": "org/repo", "extra": True},
    ):
        with pytest.raises(ForbiddenError):
            await vault.mint_jit_token(
                credential.id, task_id="t-1", scope=requested, ttl_s=60
            )
    assert minter.calls == []
    assert any(event == ("jit_mint", "denied") for event in metrics.events)


@pytest.mark.asyncio
async def test_mint_requires_binding_and_active_credential():
    minter = FakeMinter()
    vault = build_vault(minter=minter)
    credential = await register(vault)
    with pytest.raises(ForbiddenError):
        await vault.mint_jit_token(credential.id, task_id="missing", scope={}, ttl_s=60)
    wrong_owner = build_vault(minter=minter, alerts=None)
    credential2 = await register(wrong_owner, owner="u-2")
    with pytest.raises(ForbiddenError):
        await wrong_owner.mint_jit_token(credential2.id, task_id="t-1", scope={}, ttl_s=60)
    await vault.revoke(credential.id, "u-1")
    with pytest.raises(ForbiddenError):
        await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    assert minter.calls == []


@pytest.mark.asyncio
async def test_mint_requires_configured_minter():
    vault = build_vault(minter=None)
    credential = await register(vault)
    with pytest.raises(ForbiddenError):
        await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)


@pytest.mark.asyncio
async def test_mint_ttl_must_be_positive():
    minter = FakeMinter()
    vault = build_vault(minter=minter)
    credential = await register(vault)
    with pytest.raises(ValidationError):
        await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=0)


@pytest.mark.asyncio
async def test_minter_failure_audited_without_revoking():
    minter = FakeMinter(fail=True)
    audit = MemoryAuditRepo()
    vault = build_vault(minter=minter, audit=audit)
    credential = await register(vault)
    with pytest.raises(UpstreamError):
        await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    assert (await vault.list("u-1"))[0].status == "active"
    entries, _ = await audit.query(None, 1, 100)
    assert any(entry.action == "credential.jit_mint_failed" for entry in entries)
    assert await audit.verify_chain()


@pytest.mark.asyncio
async def test_revoke_jit_tokens_revokes_each_and_is_idempotent():
    minter = FakeMinter()
    vault = build_vault(minter=minter)
    credential = await register(vault)
    await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    assert await vault.revoke_jit_tokens("t-1") == 2
    assert minter.revoked == ["jit-token-abc", "jit-token-abc"]
    assert await vault.revoke_jit_tokens("t-1") == 0


@pytest.mark.asyncio
async def test_revoke_jit_tokens_swallows_minter_errors():
    class FlakyMinter(FakeMinter):
        async def revoke(self, token: str) -> None:
            self.revoked.append(token)
            raise UpstreamError("revocation failed")

    minter = FlakyMinter()
    vault = build_vault(minter=minter)
    credential = await register(vault)
    await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    assert await vault.revoke_jit_tokens("t-1") == 1
    assert minter.revoked == ["jit-token-abc"]


@pytest.mark.asyncio
async def test_jit_token_never_in_logs_or_audit(caplog):
    caplog.set_level(logging.DEBUG)
    audit = MemoryAuditRepo()
    vault = build_vault(minter=FakeMinter(), audit=audit)
    credential = await register(vault)
    token = await vault.mint_jit_token(credential.id, task_id="t-1", scope={}, ttl_s=60)
    entries, _ = await audit.query(None, 1, 100)
    assert token not in caplog.text
    assert token not in repr(entries)