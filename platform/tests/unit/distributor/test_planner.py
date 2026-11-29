"""T6: idempotent distribution planning and credential/host checks."""

from __future__ import annotations

import pytest

from services.distributor.planner import (
    branch_in_scope,
    distribution_id,
    path_within,
)
from tidal.distribution import CredentialPurpose, DistributionTarget
from tidal.errors import ValidationError


def git_target(**overrides) -> DistributionTarget:
    data = {
        "kind": "git_push",
        "host": "git.example.com",
        "repo": "org/repo",
        "branch": "feature/x",
    }
    data.update(overrides)
    return DistributionTarget(**data)


def params(*targets: dict) -> dict:
    return {"distribution": list(targets)}


@pytest.mark.asyncio
async def test_plan_is_idempotent_and_uses_task_owner(stack):
    task = await stack.add_task(params=params(git_target().model_dump(mode="json")))
    await stack.register_credential(CredentialPurpose.GIT_PUSH, owner="u-1")
    first = await stack.planner.plan(task)
    second = await stack.planner.plan(task)
    assert [item.id for item in first] == [item.id for item in second]
    assert first[0].state == "pending"
    assert first[0].owner_uid == "u-1"
    assert first[0].attempts == 0
    assert len(await stack.store.list_by_task(task.id)) == 1
    assert await stack.audit.verify_chain()


@pytest.mark.asyncio
async def test_plan_without_targets_returns_empty(stack):
    task = await stack.add_task()
    assert await stack.planner.plan(task) == []


@pytest.mark.asyncio
async def test_plan_rejects_missing_or_mismatched_credentials(stack):
    task = await stack.add_task(params=params(git_target().model_dump(mode="json")))
    with pytest.raises(ValidationError):
        await stack.planner.plan(task)
    await stack.register_credential(CredentialPurpose.FILE_SYNC, host="git.example.com")
    with pytest.raises(ValidationError):
        await stack.planner.plan(task)


@pytest.mark.asyncio
async def test_plan_never_uses_another_users_credentials(stack):
    await stack.register_credential(CredentialPurpose.GIT_PUSH, owner="u-1")
    task = await stack.add_task(
        owner="u-2", params=params(git_target().model_dump(mode="json"))
    )
    with pytest.raises(ValidationError):
        await stack.planner.plan(task)


@pytest.mark.asyncio
async def test_plan_enforces_git_scope(stack):
    task = await stack.add_task(params=params(git_target().model_dump(mode="json")))
    await stack.register_credential(
        CredentialPurpose.GIT_PUSH, scope={"repo": "org/other", "branch": "feature/*"}
    )
    with pytest.raises(ValidationError):
        await stack.planner.plan(task)


@pytest.mark.asyncio
async def test_plan_file_sync_scope_and_host(stack):
    task = await stack.add_task(
        params=params(
            {"kind": "file_sync", "path_prefix": "reports/2026", "host": "files.example.com"}
        )
    )
    await stack.register_credential(
        CredentialPurpose.FILE_SYNC,
        host="files.example.com",
        scope={"path_prefix": "reports"},
    )
    assert (await stack.planner.plan(task))[0].state == "pending"
    other = await stack.add_task(
        task_id="x" * 32,
        params=params(
            {"kind": "file_sync", "path_prefix": "private/2026", "host": "files.example.com"}
        ),
    )
    with pytest.raises(ValidationError):
        await stack.planner.plan(other)


@pytest.mark.asyncio
async def test_plan_webhook_scope_and_host(stack):
    task = await stack.add_task(
        params=params(
            {
                "kind": "webhook",
                "webhook_url": "https://hooks.example.com/hooks/task",
            }
        )
    )
    await stack.register_credential(
        CredentialPurpose.WEBHOOK, host="hooks.example.com", scope={"path_prefix": "/hooks"}
    )
    assert (await stack.planner.plan(task))[0].state == "pending"
    other = await stack.add_task(
        task_id="y" * 32,
        params=params(
            {
                "kind": "webhook",
                "webhook_url": "https://hooks.example.com/private/task",
            }
        ),
    )
    with pytest.raises(ValidationError):
        await stack.planner.plan(other)


@pytest.mark.asyncio
async def test_plan_console_needs_no_credential(stack):
    task = await stack.add_task(params=params({"kind": "console"}))
    records = await stack.planner.plan(task)
    assert records[0].target.kind == "console"


@pytest.mark.asyncio
async def test_plan_rejects_too_many_targets(stack):
    task = await stack.add_task(params={"distribution": [{"kind": "console"}] * 11})
    with pytest.raises(ValidationError):
        await stack.planner.plan(task)


def test_distribution_id_is_deterministic():
    target = git_target()
    assert distribution_id("t1", 0, target) == distribution_id("t1", 0, target)
    assert distribution_id("t1", 0, target) != distribution_id("t1", 1, target)
    assert len(distribution_id("t1", 0, target)) == 32


def test_scope_helpers():
    assert branch_in_scope("feature/x", {"branch": "feature/*"})
    assert branch_in_scope("main", {"branch": "main"})
    assert not branch_in_scope("main", {"branch": "feature/*"})
    assert branch_in_scope("release/1", {"branches": ["release/*", "main"]})
    assert path_within("reports/2026", "reports")
    assert path_within("reports", "reports")
    assert not path_within("reports-other", "reports")