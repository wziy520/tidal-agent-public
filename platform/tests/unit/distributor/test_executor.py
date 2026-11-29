"""T10: distribution executor state machine, retries, bindings and audit."""

from __future__ import annotations

import json

import pytest

from tidal.distribution import CredentialPurpose, DistributionTarget
from tidal.errors import Conflict, NotFound, ValidationError
from tidal.statemachine import TaskState

from .conftest import FakeGitHost, Stack


async def planned_git(stack, *, task_id="t" * 32, owner="u-1", target=None, after_plan=None):
    target = target or DistributionTarget(
        kind="git_push", host="git.example.com", repo="org/repo", branch="feature/x"
    )
    task = await stack.add_task(
        task_id=task_id, owner=owner, params={"distribution": [target.model_dump(mode="json")]}
    )
    await stack.register_credential(CredentialPurpose.GIT_PUSH, owner=owner)
    records = await stack.planner.plan(task)
    if after_plan is not None:
        records = [await after_plan(records[0])]
    return task, records[0]


@pytest.mark.asyncio
async def test_git_delivery_end_to_end(stack):
    task, record = await planned_git(stack)
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert result.result_ref == "new-sha"
    assert result.attempts == 1
    assert stack.notifier.calls
    uid, event, payload = stack.notifier.calls[-1]
    assert uid == "u-1" and event == "distribution.delivered"
    assert payload["distribution_id"] == record.id
    assert "params" not in payload
    assert task.params["distribution"] != payload
    assert ("distribution:git_push", "delivered") in stack.metrics.events
    entries, _ = await stack.audit.query(None, 1, 100)
    actions = {entry.action for entry in entries}
    assert {"distribution.planned", "distribution.started", "distribution.delivered"} <= actions
    assert await stack.audit.verify_chain()


@pytest.mark.asyncio
async def test_execute_is_idempotent_after_delivery(stack):
    _, record = await planned_git(stack)
    first = await stack.executor.execute(record.id)
    calls = len(stack.git.calls)
    second = await stack.executor.execute(record.id)
    assert second == first
    assert len(stack.git.calls) == calls


@pytest.mark.asyncio
async def test_console_target_delivers_without_credentials(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})
    record = (await stack.planner.plan(task))[0]
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert result.result_ref == task.result_uri


@pytest.mark.asyncio
async def test_in_progress_and_exhausted_records_conflict(stack):
    _, record = await planned_git(stack)
    await stack.store.save(record.transition("distributing", record.updated_at))
    with pytest.raises(Conflict):
        await stack.executor.execute(record.id)
    exhausted = record.model_copy(update={"state": "failed", "attempts": 3, "error": "x"})
    await stack.store.save(exhausted)
    with pytest.raises(Conflict):
        await stack.executor.execute(record.id)


@pytest.mark.asyncio
async def test_failed_delivery_can_retry_once_per_attempt(stack):
    stack.git = FakeGitHost(failures=1)
    from services.distributor.gitproxy import GitPushProxy

    stack.executor._git = GitPushProxy(stack.git, stack.results)
    _, record = await planned_git(stack)
    failed = await stack.executor.execute(record.id)
    assert failed.state == "failed"
    assert failed.attempts == 1
    assert failed.error
    retried = await stack.executor.execute(record.id)
    assert retried.state == "delivered"
    assert retried.attempts == 2


@pytest.mark.asyncio
async def test_missing_task_fails_closed(stack):
    _, record = await planned_git(stack)
    ghost = record.model_copy(update={"task_id": "missing"})
    await stack.store.save(ghost)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert result.attempts == 1
    assert "task" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_non_terminal_task_is_rejected_without_state_change(stack):
    target = DistributionTarget(kind="console")
    task = await stack.add_task(
        state=TaskState.RUNNING, params={"distribution": [target.model_dump(mode="json")]}
    )
    record = (await stack.planner.plan(task))[0]
    with pytest.raises(Conflict):
        await stack.executor.execute(record.id)
    stored = await stack.store.get(record.id)
    assert stored is not None and stored.state == "pending" and stored.attempts == 0


@pytest.mark.asyncio
async def test_record_owner_mismatch_fails_without_touching_vault(stack):
    async def tamper(record):
        changed = record.model_copy(update={"owner_uid": "u-2"})
        await stack.store.save(changed)
        return changed

    _, record = await planned_git(stack, after_plan=tamper)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert (await stack.vault.list("u-1"))[0].last_used_at is None
    entries, _ = await stack.audit.query(None, 1, 100)
    assert not any(entry.action == "credential.use" for entry in entries)


@pytest.mark.asyncio
async def test_file_sync_delivery_uses_tenant_prefix(stack):
    target = DistributionTarget(kind="file_sync", path_prefix="reports/2026")
    task = await stack.add_task(params={"distribution": [target.model_dump(mode="json")]})
    stack.results.blobs[task.result_uri] = b"file-result"
    await stack.register_credential(CredentialPurpose.FILE_SYNC, host="files.example.com")
    record = (await stack.planner.plan(task))[0]
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert result.result_ref.startswith("memory://tenants/tenant-1/users/u-1/reports/2026/")


@pytest.mark.asyncio
async def test_webhook_delivery_signs_and_delivers(stack):
    target = DistributionTarget(
        kind="webhook", webhook_url="https://hooks.example.com/hooks/task"
    )
    task = await stack.add_task(params={"distribution": [target.model_dump(mode="json")]})
    await stack.register_credential(
        CredentialPurpose.WEBHOOK, host="hooks.example.com", scope={"path_prefix": "/hooks"}
    )
    record = (await stack.planner.plan(task))[0]
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert len(stack.webhook_requests) == 1
    body = json.loads(stack.webhook_requests[0].content)
    assert body["payload"]["task_id"] == task.id
    assert "user-token" not in stack.webhook_requests[0].content.decode()
    assert "x-tidal-signature" in stack.webhook_requests[0].headers


@pytest.mark.asyncio
async def test_notifier_failure_does_not_change_delivery(stack):
    stack.notifier.fail = True
    _, record = await planned_git(stack)
    result = await stack.executor.execute(record.id)
    assert result.state == "delivered"
    assert ("notifier", "failed") in stack.metrics.events


@pytest.mark.asyncio
async def test_unexpected_exception_is_sanitized(stack):
    stack.git = FakeGitHost(error=RuntimeError("user-token leaked"))
    from services.distributor.gitproxy import GitPushProxy

    stack.executor._git = GitPushProxy(stack.git, stack.results)
    _, record = await planned_git(stack)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert "user-token" not in (result.error or "")
    assert result.error == "distribution failed"


@pytest.mark.asyncio
async def test_scope_violation_fails_before_git_host(stack):
    async def broaden(record):
        changed = record.model_copy(
            update={
                "target": DistributionTarget(
                    kind="git_push",
                    host="git.example.com",
                    repo="org/repo",
                    branch="main",
                )
            }
        )
        await stack.store.save(changed)
        return changed

    _, record = await planned_git(stack, after_plan=broaden)
    result = await stack.executor.execute(record.id)
    assert result.state == "failed"
    assert stack.git.calls == []


class FakeMinter:
    def __init__(self) -> None:
        self.revoked: list[str] = []

    async def exchange(self, *, host, scope, secret, ttl_s):
        return "jit-token"

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)


@pytest.mark.asyncio
async def test_distribute_task_plans_and_revokes_jit_tokens():
    minter = FakeMinter()
    stack = Stack(minter=minter)
    credential = await stack.register_credential(CredentialPurpose.GIT_PUSH)
    task = await stack.add_task(
        params={
            "distribution": [
                {
                    "kind": "git_push",
                    "host": "git.example.com",
                    "repo": "org/repo",
                    "branch": "feature/x",
                }
            ]
        }
    )
    await stack.vault.mint_jit_token(
        credential.id, task_id=task.id, scope={}, ttl_s=60
    )
    records = await stack.service.distribute(task.id)
    assert [record.state for record in records] == ["delivered"]
    assert minter.revoked == ["jit-token"]


@pytest.mark.asyncio
async def test_distribute_task_revokes_jit_tokens_even_when_planning_fails():
    minter = FakeMinter()
    stack = Stack(minter=minter)
    credential = await stack.register_credential(
        CredentialPurpose.GIT_PUSH, host="git.example.com"
    )
    task = await stack.add_task(
        params={
            "distribution": [
                {
                    "kind": "git_push",
                    "host": "unknown.example.com",
                    "repo": "org/repo",
                    "branch": "feature/x",
                }
            ]
        }
    )
    await stack.vault.mint_jit_token(
        credential.id, task_id=task.id, scope={}, ttl_s=60
    )
    with pytest.raises(ValidationError):
        await stack.service.distribute(task.id)
    assert minter.revoked == ["jit-token"]


@pytest.mark.asyncio
async def test_distribute_task_requires_terminal_task(stack):
    pending = await stack.add_task(state=TaskState.RUNNING)
    with pytest.raises(Conflict):
        await stack.service.distribute(pending.id)
    with pytest.raises(NotFound):
        await stack.service.distribute("missing")