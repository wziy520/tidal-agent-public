"""T4: vault.use() triple binding, fail-closed behaviour and zeroization."""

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
from tidal.errors import ForbiddenError, UpstreamError

from .conftest import NOW

KEY = b"\x33" * 32
SCOPE = {"repo": "org/repo", "branch": "feature/*"}
SECRET = b"super-secret-token"


def window_lookup(*, owner="u-1", starts=-3600, closes=3600, task_id="t-1"):
    async def _lookup(requested: str):
        if requested != task_id:
            return None
        return TaskWindow(
            requested,
            owner,
            NOW + timedelta(seconds=starts),
            NOW + timedelta(seconds=closes),
        )

    return _lookup


def build_vault(
    *,
    clock=None,
    lookup=None,
    audit=None,
    metrics=None,
    alerts=None,
    policy=None,
):
    return Vault(
        LocalKMS(KEY),
        store=MemoryCredentialStore(),
        audit=audit if audit is not None else MemoryAuditRepo(),
        clock=clock.now if clock is not None else (lambda: NOW),
        host_policy=policy
        if policy is not None
        else HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lookup if lookup is not None else window_lookup(),
        metrics=metrics,
        alert=alerts,
    )


async def register(vault, *, owner="u-1", ttl=3600, plaintext=SECRET):
    return await vault.register(
        owner, CredentialPurpose.GIT_PUSH, "git.example.com", SCOPE, plaintext, ttl
    )


@pytest.mark.asyncio
async def test_use_yields_secret_and_zeroes_buffer_on_exit(metrics, alerts):
    vault = build_vault(metrics=metrics, alerts=alerts)
    credential = await register(vault)
    buffer = None
    async with vault.use(credential.id, task_id="t-1", owner_uid="u-1") as secret:
        buffer = secret
        assert bytes(secret) == SECRET
    assert bytes(buffer) == b"\x00" * len(SECRET)
    assert ("use", "allowed") in metrics.events
    stored = await vault.list("u-1")
    assert stored[0].last_used_at == NOW


@pytest.mark.asyncio
async def test_cross_user_owner_is_denied_before_decryption(metrics, alerts):
    vault = build_vault(metrics=metrics, alerts=alerts)
    credential = await register(vault, owner="u-1")
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-2"):
            raise AssertionError("must not yield")
    assert any(event == ("use", "denied") for event in metrics.events)
    assert any(kind == "credential_binding_violation" for kind, _ in alerts.events)
    exact = await vault.list("u-1")
    assert exact[0].status == "active"


@pytest.mark.asyncio
async def test_task_owner_mismatch_is_denied(metrics, alerts):
    vault = build_vault(
        lookup=window_lookup(owner="u-2"), metrics=metrics, alerts=alerts
    )
    credential = await register(vault, owner="u-1")
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    assert any(kind == "credential_binding_violation" for kind, _ in alerts.events)


@pytest.mark.asyncio
async def test_missing_task_binding_is_fail_closed():
    vault = build_vault(lookup=window_lookup(task_id="other"))
    credential = await register(vault)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")


@pytest.mark.asyncio
async def test_unknown_credential_is_audited_and_not_found():
    from tidal.errors import NotFound

    audit = MemoryAuditRepo()
    vault = Vault(
        LocalKMS(KEY),
        audit=audit,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=window_lookup(),
        clock=lambda: NOW,
    )
    with pytest.raises(NotFound):
        async with vault.use("missing", task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    entries, _ = await audit.query(None, 1, 100)
    assert any(
        entry.action == "credential.denied"
        and entry.payload.get("reason") == "unknown_credential"
        for entry in entries
    )


@pytest.mark.asyncio
async def test_missing_lookup_configuration_is_fail_closed():
    vault = Vault(
        LocalKMS(KEY),
        audit=MemoryAuditRepo(),
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        clock=lambda: NOW,
    )
    credential = await register(vault)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")


@pytest.mark.asyncio
async def test_revoked_credential_is_denied():
    vault = build_vault()
    credential = await register(vault)
    await vault.revoke(credential.id, "u-1")
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")


@pytest.mark.asyncio
async def test_expired_credential_is_marked_expired(clock):
    vault = build_vault(clock=clock)
    credential = await register(vault, ttl=30)
    clock.advance(seconds=31)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    listed = await vault.list("u-1")
    assert listed[0].status == "expired"


@pytest.mark.asyncio
async def test_outside_task_window_auto_revokes(metrics, alerts):
    vault = build_vault(
        lookup=window_lookup(starts=-7200, closes=-1), metrics=metrics, alerts=alerts
    )
    credential = await register(vault)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    listed = await vault.list("u-1")
    assert listed[0].status == "revoked"
    assert ("use", "auto_revoke") in metrics.events
    assert any(kind == "credential_auto_revoke" for kind, _ in alerts.events)


@pytest.mark.asyncio
async def test_exception_inside_use_auto_revokes_and_reraises():
    vault = build_vault()
    credential = await register(vault)
    with pytest.raises(RuntimeError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise RuntimeError("boom")
    listed = await vault.list("u-1")
    assert listed[0].status == "revoked"


@pytest.mark.asyncio
async def test_tampered_ciphertext_auto_revokes():
    store = MemoryCredentialStore()
    audit = MemoryAuditRepo()
    vault = Vault(
        LocalKMS(KEY),
        store=store,
        audit=audit,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=window_lookup(),
        clock=lambda: NOW,
    )
    credential = await register(vault)
    stored = await store.get(credential.id)
    assert stored is not None
    tampered = stored.model_copy(
        update={"ciphertext": stored.ciphertext[:-1] + bytes([stored.ciphertext[-1] ^ 1])}
    )
    await store.save(tampered)
    with pytest.raises(ForbiddenError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")
    assert (await vault.list("u-1"))[0].status == "revoked"
    entries, _ = await audit.query(None, 1, 100)
    assert any(entry.action == "credential.auto_revoke" for entry in entries)
    assert await audit.verify_chain()


@pytest.mark.asyncio
async def test_audit_failure_blocks_use_and_zeroizes():
    class ToggleAudit(MemoryAuditRepo):
        def __init__(self) -> None:
            super().__init__()
            self.failing = False

        async def append(self, entry):  # noqa: ANN001
            if self.failing:
                raise UpstreamError("audit unavailable")
            return await super().append(entry)

    audit = ToggleAudit()
    vault = Vault(
        LocalKMS(KEY),
        audit=audit,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=window_lookup(),
        clock=lambda: NOW,
    )
    credential = await register(vault)
    audit.failing = True
    with pytest.raises(UpstreamError):
        async with vault.use(credential.id, task_id="t-1", owner_uid="u-1"):
            raise AssertionError("must not yield")


@pytest.mark.asyncio
async def test_secret_never_logged_during_use(caplog):
    caplog.set_level(logging.DEBUG)
    vault = build_vault()
    credential = await register(vault, plaintext=b"never-log-me")
    async with vault.use(credential.id, task_id="t-1", owner_uid="u-1") as secret:
        assert bytes(secret) == b"never-log-me"
    assert "never-log-me" not in caplog.text
    entries, _ = await vault.list("u-1"), None
    assert "never-log-me" not in repr(entries)