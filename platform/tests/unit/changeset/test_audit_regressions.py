"""Regression tests for the 2026-11-23 gateway logic audit (changesets)."""

from __future__ import annotations

import asyncio

import pytest

from services.distributor.changeset import ChangesetService
from services.distributor.changeset_io import MergeRequestFailed, PushResult
from services.distributor.preview_store import FilePreviewStore
from tidal.changeset import Changeset, ChangesetTarget, PlanState
from tidal.errors import Conflict, ForbiddenError, ValidationError

from .conftest import FakePusher, Stack


async def _make_plan(stack: Stack):
    task = await stack.add_task()
    plan = await stack.service.create_plan(
        task=task, owner_uid="u-1", spec=stack.spec()
    )
    return task, plan


# --- P0-1: branch scope is enforced at plan time and before any push -------


@pytest.mark.asyncio
async def test_plan_rejects_head_branch_outside_credential_scope():
    stack = Stack()
    await stack.register_credential(
        scope={"repo": "org/a", "branch": "feature/*"}
    )
    task = await stack.add_task()
    with pytest.raises(ForbiddenError):
        await stack.service.create_plan(
            task=task, owner_uid="u-1", spec=stack.spec()
        )
    assert stack.pusher.pushes == []
    assert stack.previewer.calls == []


@pytest.mark.asyncio
async def test_head_branch_template_must_stay_under_tidal_prefix():
    stack = Stack()
    await stack.register_credential()
    task = await stack.add_task()
    with pytest.raises(ValidationError):
        await stack.service.create_plan(
            task=task,
            owner_uid="u-1",
            spec=stack.spec(head_branch_template="release/{task_id}"),
        )
    assert stack.pusher.pushes == []


@pytest.mark.asyncio
async def test_execute_one_fails_out_of_scope_with_zero_network_calls():
    stack = Stack()
    task = await stack.add_task()
    plan = await stack.service.create_plan(
        task=task, owner_uid="u-1", spec=stack.spec()
    )
    credential = await stack.register_credential(
        scope={"repo": "org/a", "branch": "feature/*"}
    )
    credentials = await stack.vault.list("u-1")
    target = plan.targets[0]
    cs = Changeset(
        changeset_id="cs-1",
        plan_id=plan.plan_id,
        repo=target.repo,
        base_branch=target.base_branch,
        head_branch=target.head_branch,
        updated_at=stack.clock.now(),
    )
    await stack.store.save_changeset(cs)
    updated, outcome = await stack.service._execute_one(
        plan, task, target, cs, credentials, b"patch", None
    )
    assert outcome == "failed"
    assert updated.error == "outside_credential_scope"
    assert credential.id in {item.id for item in credentials}
    assert stack.pusher.pushes == []


def test_base_branch_is_checked_when_scope_declares_it():
    from services.distributor.changeset import _target_in_scope

    target = ChangesetTarget(
        repo="org/a",
        base_branch="develop",
        head_branch="tidal/x",
        change_hash="a" * 16,
    )
    assert not _target_in_scope(
        {"repo": "org/a", "branch": "tidal/*", "base_branch": "main"}, target
    )
    assert _target_in_scope(
        {"repo": "org/a", "branch": "tidal/*", "base_branch": "develop"}, target
    )


# --- P2-13: previews survive a restart / replica hand-off ------------------


def _rebuild(stack: Stack, previews) -> ChangesetService:
    return ChangesetService(
        store=stack.store,
        tasks=stack.tasks,
        vault=stack.vault,
        results=stack.results,
        pusher=stack.pusher,
        previewer=stack.previewer,
        audit=stack.audit,
        notifier=stack.notifier,
        clock=stack.clock.now,
        preview_ttl_s=3600,
        preview_repo=previews,
    )


@pytest.mark.asyncio
async def test_persisted_preview_is_executable_after_restart(tmp_path):
    stack = Stack()
    await stack.register_credential()
    task, plan = await _make_plan(stack)
    previews = FilePreviewStore(tmp_path / "previews.json")

    first = _rebuild(stack, previews)
    await first.preview(plan.plan_id, owner_uid="u-1")

    second = _rebuild(stack, previews)  # fresh process, empty in-memory cache
    report = await second.execute(plan.plan_id, owner_uid="u-1")
    assert report.plan.state is PlanState.DELIVERED
    assert len(stack.pusher.pushes) == len(stack.repos)


# --- P2-14: concurrent execute pushes exactly once -------------------------


@pytest.mark.asyncio
async def test_concurrent_execute_is_single_flight():
    stack = Stack()
    await stack.register_credential()
    _task, plan = await _make_plan(stack)
    await stack.service.preview(plan.plan_id, owner_uid="u-1")
    results = await asyncio.gather(
        stack.service.execute(plan.plan_id, owner_uid="u-1"),
        stack.service.execute(plan.plan_id, owner_uid="u-1"),
        return_exceptions=True,
    )
    conflicts = [item for item in results if isinstance(item, Conflict)]
    reports = [item for item in results if not isinstance(item, BaseException)]
    assert len(reports) == 1
    assert len(conflicts) == 1
    assert len(stack.pusher.pushes) == len(stack.repos)


# --- P2-16: MR failure is retried without re-pushing the branch ------------


class FlakyMRPusher(FakePusher):
    def __init__(self) -> None:
        super().__init__()
        self.resumes = 0

    async def push(self, *, task, target, patch, secret, draft):
        self.pushes.append({"repo": target.repo})
        raise MergeRequestFailed("mr backend down", commit_sha="sha-1")

    async def resume_merge_request(self, *, task, target, patch, secret, draft):
        self.resumes += 1
        return PushResult(pr_url="https://git.example.com/mr/1")


@pytest.mark.asyncio
async def test_merge_request_retry_does_not_push_again():
    pusher = FlakyMRPusher()
    stack = Stack(pusher=pusher)
    await stack.register_credential()
    task, plan = await _make_plan(stack)
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    failed = report.changesets[0]
    assert failed.error == "merge_request_failed"
    assert failed.commit_sha == "sha-1"
    assert len(pusher.pushes) == len(stack.repos)

    retried = await stack.service.retry_changeset(
        failed.changeset_id, owner_uid="u-1"
    )
    assert retried.state.value == "open", retried.error
    assert retried.commit_sha == "sha-1"
    assert pusher.resumes >= 1
    assert len(pusher.pushes) == len(stack.repos)  # no additional pushes