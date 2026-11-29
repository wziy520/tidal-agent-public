"""Contract §13.4 security invariants, one explicit test per invariant."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from services.distributor.gitproxy import GitPushProxy, HttpGitHost
from services.mcpgateway.errors import BlockedDestination
from tidal.distribution import CredentialPurpose, DistributionTarget
from tidal.errors import ForbiddenError, ValidationError

from .conftest import Stack


async def git_record(stack, *, owner="u-1", task_id="t" * 32):
    target = DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )
    task = await stack.add_task(
        task_id=task_id,
        owner=owner,
        params={"distribution": [target.model_dump(mode="json")]},
    )
    credential = await stack.register_credential(CredentialPurpose.GIT_PUSH, owner=owner)
    record = (await stack.planner.plan(task))[0]
    return task, credential, record


@pytest.mark.asyncio
async def test_invariant_1_owner_binding_comes_from_task_record(stack):
    task, credential, record = await git_record(stack, owner="u-1")
    # A tampered distribution record cannot redirect the vault lookup.
    tampered = record.model_copy(update={"owner_uid": "u-2"})
    await stack.store.save(tampered)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert result.error == "owner binding mismatch"
    assert (await stack.vault.list("u-1"))[0].last_used_at is None
    assert credential.owner_uid == task.owner_uid


@pytest.mark.asyncio
async def test_invariant_2_triple_binding_fails_closed(stack):
    _, credential, _ = await git_record(stack)
    with pytest.raises(ForbiddenError):
        async with stack.vault.use(credential.id, task_id="t" * 32, owner_uid="u-2"):
            raise AssertionError("must not yield")
    entries, _ = await stack.audit.query(None, 1, 100)
    assert any(entry.action == "credential.denied" for entry in entries)
    assert any(event == ("alert", "credential_binding_violation") for event in stack.metrics.events)
    assert (await stack.vault.list("u-1"))[0].status == "active"


@pytest.mark.asyncio
async def test_invariant_3_plaintext_not_logged_audited_or_persisted(stack, caplog):
    caplog.set_level(logging.DEBUG)
    _, credential, _ = await git_record(stack)
    async with stack.vault.use(
        credential.id, task_id="t" * 32, owner_uid="u-1"
    ) as secret:
        assert bytes(secret) == b"user-token"
    assert bytes(secret) == b"\x00" * len(secret)
    entries, _ = await stack.audit.query(None, 1, 100)
    assert "user-token" not in caplog.text
    assert "user-token" not in repr(entries)
    assert "user-token" not in repr(await stack.vault.list("u-1"))


@pytest.mark.asyncio
async def test_invariant_4_non_fast_forward_mr_and_never_force():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"head_sha": "base"})
        if request.url.path.endswith("/pushes"):
            return httpx.Response(409, json={"conflict": True})
        return httpx.Response(200, json={"web_url": "https://git.example.com/mr/9"})

    host = HttpGitHost(
        "https://git.example.com",
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://git.example.com"
        ),
    )
    stack = Stack()
    task = await stack.add_task()
    target = DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )
    proxy = GitPushProxy(host, stack.results)
    outcome = await proxy.execute(
        task=task,
        target=target,
        credential_scope={"repo": "org/repo", "branch": "feature/*"},
        secret=bytearray(b"pat"),
    )
    assert outcome.conflict and outcome.mr_url.endswith("/9")
    for request in requests:
        if request.content:
            body = json.loads(request.content)
            assert "force" not in body
            assert body.get("force") is not True


@pytest.mark.asyncio
async def test_invariant_5_audit_chain_and_outside_window_revoke(stack):
    await git_record(stack)
    credential = await stack.register_credential(
        CredentialPurpose.GIT_PUSH, ttl=86400
    )
    stack.clock.advance(seconds=7200)
    with pytest.raises(ForbiddenError):
        async with stack.vault.use(
            credential.id, task_id="t" * 32, owner_uid="u-1"
        ):
            raise AssertionError("must not yield")
    status = {
        item.id: item.status for item in await stack.vault.list("u-1")
    }[credential.id]
    assert status == "revoked"
    entries, _ = await stack.audit.query(None, 1, 100)
    assert any(entry.action == "credential.auto_revoke" for entry in entries)
    assert await stack.audit.verify_chain()


@pytest.mark.asyncio
async def test_invariant_6_host_allowlist_and_webhook_ssrf(stack):
    with pytest.raises(ValidationError):
        await stack.vault.register(
            "u-1",
            CredentialPurpose.GIT_PUSH,
            "evil.example.org",
            {"repo": "org/repo", "branch": "main"},
            b"x",
            60,
        )
    with pytest.raises(BlockedDestination):
        await stack.webhook.send(
            url="https://169.254.169.254/latest/meta-data", event="e", payload={}
        )
    assert stack.webhook_requests == []


@pytest.mark.asyncio
async def test_invariant_5_distribution_transitions_are_audited(stack):
    task, _, record = await git_record(stack)
    await stack.executor.execute(record.id)
    entries, _ = await stack.audit.query(None, 1, 100)
    actions = {entry.action for entry in entries}
    assert {"distribution.planned", "distribution.started", "distribution.delivered"} <= actions
    assert await stack.audit.verify_chain()
    assert task.is_terminal