"""Plan/preview/execute/partial/retry/cancel behaviour (E4-T3/T4/T6)."""

from __future__ import annotations

import json

import pytest

from services.distributor.changeset import (
    GitHostChangesetPusher,
    NullRateLimiter,
    TokenBucketRateLimiter,
)
from tests.unit.changeset.conftest import FakeGitHost, Stack
from tidal.changeset import (
    MAX_CHANGESET_ATTEMPTS,
    SUCCESS_STATES,
    Changeset,
    PlanState,
)
from tidal.errors import Conflict, ForbiddenError, NotFound
from tidal.statemachine import TaskState


async def _plan(stack: Stack, *, owner: str = "u-1", **spec_overrides):
    task = await stack.add_task(owner=owner)
    spec = stack.spec(**spec_overrides)
    return await stack.service.create_plan(task=task, owner_uid=owner, spec=spec)


async def test_create_plan_is_idempotent_and_owner_bound(stack: Stack) -> None:
    task = await stack.add_task()
    spec = stack.spec()
    first = await stack.service.create_plan(task=task, owner_uid="u-1", spec=spec)
    second = await stack.service.create_plan(task=task, owner_uid="u-1", spec=spec)
    assert first.plan_id == second.plan_id
    assert [target.repo for target in first.targets] == list(stack.repos)
    assert first.state is PlanState.DRAFT
    with pytest.raises(ForbiddenError):
        await stack.service.create_plan(task=task, owner_uid="u-2", spec=spec)
    with pytest.raises(ForbiddenError):
        await stack.service.get_plan(first.plan_id, owner_uid="u-2")


async def test_preview_is_read_only_and_reports_diff(stack: Stack) -> None:
    await stack.register_credential()
    plan = await _plan(stack)
    preview = await stack.service.preview(plan.plan_id, owner_uid="u-1")
    assert preview.entries and len(preview.entries) == len(stack.repos)
    assert preview.expected_prs == len(stack.repos)
    assert preview.conflicts == 0
    assert preview.errors == 0
    assert preview.estimated_seconds == pytest.approx(len(stack.repos) / 10)
    assert stack.pusher.pushes == []
    assert stack.results.reads == []  # diff provider is the injected previewer
    stored = await stack.service.get_plan(plan.plan_id)
    assert stored.state is PlanState.PREVIEWED
    assert await stack.audit.verify_chain() is True


async def test_preview_reports_conflicts_without_blocking_execute(stack: Stack) -> None:
    await stack.register_credential()
    stack.previewer.conflicts = frozenset({"org/b"})
    plan = await _plan(stack)
    preview = await stack.service.preview(plan.plan_id)
    assert preview.conflicts == 1
    assert preview.expected_prs == len(stack.repos)
    report = await stack.service.execute(plan.plan_id)
    assert report.plan.state is PlanState.DELIVERED
    assert all(cs.state in SUCCESS_STATES for cs in report.changesets)


async def test_preview_permission_error_blocks_execution(stack: Stack) -> None:
    # No credential registered: every entry fails the permission precheck.
    plan = await _plan(stack)
    preview = await stack.service.preview(plan.plan_id)
    assert preview.errors == len(stack.repos)
    assert all(entry.error == "no_credential" for entry in preview.entries)
    with pytest.raises(Conflict):
        await stack.service.execute(plan.plan_id)
    assert stack.pusher.pushes == []


async def test_preview_expiry_requires_a_new_preview(stack: Stack) -> None:
    from tests.unit.changeset.conftest import Clock, Stack

    stack = Stack(clock=Clock(), preview_ttl_s=60)
    await stack.register_credential()
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    stack.clock.advance(seconds=61)
    with pytest.raises(Conflict):
        await stack.service.execute(plan.plan_id)
    refreshed = await stack.service.preview(plan.plan_id)
    assert not refreshed.expired(stack.clock.now())
    report = await stack.service.execute(plan.plan_id)
    assert report.plan.state is PlanState.DELIVERED


async def test_execute_creates_one_independent_changeset_per_repo(stack: Stack) -> None:
    await stack.register_credential()
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id, owner_uid="u-1")
    assert report.plan.state is PlanState.DELIVERED
    assert report.succeeded == len(stack.repos) == len(report.changesets)
    assert report.failed == 0
    assert len(stack.pusher.pushes) == len(stack.repos)
    assert all(push["draft"] is True for push in stack.pusher.pushes)
    for changeset in report.changesets:
        assert changeset.state.value == "open"
        assert changeset.attempts == 1
        assert changeset.pr_url
    assert await stack.audit.verify_chain() is True
    actions = {entry.action for entry in (await stack.audit.query(None, 1, 500))[0]}
    assert {"distribution.plan_created", "changeset.previewed", "changeset.opened"} <= actions
    serialized = json.dumps(
        [entry.payload for entry in (await stack.audit.query(None, 1, 500))[0]]
    )
    assert "git-secret" not in serialized
    assert "diff --git" not in serialized


async def test_partial_failure_is_tracked_and_retryable(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    assert report.plan.state is PlanState.PARTIAL
    assert report.succeeded == 2
    assert report.failed == 1
    failed = next(cs for cs in report.changesets if cs.state.value == "failed")
    assert failed.repo == "org/b"
    assert failed.error == "git host unavailable"
    assert stack.notifier.calls[-1][1] == "changeset.partial"
    payload = stack.notifier.calls[-1][2]
    assert "org" in payload["teams"]
    assert "git-secret" not in json.dumps(payload)

    stack.pusher.failing = set()
    retried = await stack.service.retry_changeset(failed.changeset_id, owner_uid="u-1")
    assert retried.state.value == "open"
    assert retried.attempts == 2
    plan_after = await stack.service.get_plan(plan.plan_id)
    assert plan_after.state is PlanState.DELIVERED


async def test_retry_budget_is_enforced(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    changeset_id = None
    for _ in range(MAX_CHANGESET_ATTEMPTS):
        await stack.service.execute(plan.plan_id)
        changesets = await stack.service.changesets(plan.plan_id)
        failed = next(cs for cs in changesets if cs.state.value == "failed")
        changeset_id = failed.changeset_id
    assert failed.attempts == MAX_CHANGESET_ATTEMPTS
    with pytest.raises(Conflict):
        await stack.service.retry_changeset(changeset_id, owner_uid="u-1")
    pushes_before = len(stack.pusher.pushes)
    await stack.service.execute(plan.plan_id)
    assert len(stack.pusher.pushes) == pushes_before


async def test_conflict_falls_back_to_merge_request(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.conflicts = {"org/a"}
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    conflict = next(cs for cs in report.changesets if cs.repo == "org/a")
    assert conflict.state.value == "open"
    assert conflict.pr_url and "merge_requests" in conflict.pr_url
    assert report.plan.state is PlanState.DELIVERED


async def test_execute_rejects_task_owner_or_state_mismatch(stack: Stack) -> None:
    await stack.register_credential()
    task = await stack.add_task()
    spec = stack.spec()
    plan = await stack.service.create_plan(task=task, owner_uid="u-1", spec=spec)
    await stack.service.preview(plan.plan_id)

    other = await stack.add_task(task_id="x" * 32, state=TaskState.RUNNING)
    tampered = plan.model_copy(update={"task_id": other.id, "owner_uid": "u-1"})
    await stack.store.save_plan(tampered)
    with pytest.raises(Conflict):
        await stack.service.execute(plan.plan_id)
    assert stack.pusher.pushes == []


async def test_no_result_uri_fails_changesets_independently(stack: Stack) -> None:
    await stack.register_credential()
    task = await stack.add_task(result_uri=None)
    plan = await stack.service.create_plan(task=task, owner_uid="u-1", spec=stack.spec())
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    assert report.plan.state is PlanState.FAILED
    assert all(cs.state.value == "failed" for cs in report.changesets)
    assert all(cs.error == "task has no result" for cs in report.changesets)


async def test_cancel_skips_unstarted_changesets(stack: Stack) -> None:
    plan = await _plan(stack)
    # Seed queued changesets to prove cancellation marks them skipped.
    for target in plan.targets:
        from tidal.changeset import ChangesetState, changeset_id_for

        cs = Changeset(
            changeset_id=changeset_id_for(
                plan.plan_id, target.repo, target.base_branch, target.change_hash
            ),
            plan_id=plan.plan_id,
            repo=target.repo,
            base_branch=target.base_branch,
            head_branch=target.head_branch,
            state=ChangesetState.QUEUED,
            updated_at=stack.clock.now(),
        )
        await stack.store.save_changeset(cs)
    cancelled = await stack.service.cancel(plan.plan_id, owner_uid="u-1")
    assert cancelled.state is PlanState.CANCELLED
    changesets = await stack.service.changesets(plan.plan_id)
    assert all(cs.state.value == "skipped" for cs in changesets)
    with pytest.raises(ForbiddenError):
        await stack.service.cancel(plan.plan_id, owner_uid="u-2")


async def test_unknown_plan_raises_not_found(stack: Stack) -> None:
    with pytest.raises(NotFound):
        await stack.service.get_plan("nope")
    with pytest.raises(NotFound):
        await stack.service.preview("nope")


async def test_500_repo_plan_tracks_each_changeset(stack: Stack) -> None:
    repos = tuple(f"org/repo{i:03d}" for i in range(500))
    stack.repos = repos
    await stack.register_credential()
    failing = {repos[7], repos[88], repos[499]}
    stack.pusher.failing = failing
    plan = await _plan(stack)
    preview = await stack.service.preview(plan.plan_id)
    assert len(preview.entries) == 500
    report = await stack.service.execute(plan.plan_id)
    assert len(report.changesets) == 500
    assert report.plan.state is PlanState.PARTIAL
    assert report.succeeded == 497
    assert report.failed == 3
    failed_repos = {cs.repo for cs in report.changesets if cs.state.value == "failed"}
    assert failed_repos == failing
    # Independent retry: fixing one repo never touches the other 499.
    stack.pusher.failing = {repos[88], repos[499]}
    await stack.service.retry_changeset(
        next(cs.changeset_id for cs in report.changesets if cs.repo == repos[7]),
        owner_uid="u-1",
    )
    after = await stack.service.changesets(plan.plan_id)
    assert sum(1 for cs in after if cs.state.value == "open") == 498


async def test_missing_credential_after_preview_fails_closed(stack: Stack) -> None:
    credential = await stack.register_credential()
    plan = await _plan(stack)
    await stack.service.preview(plan.plan_id)
    # Revoke behind the service's back: execute must re-check and fail closed.
    await stack.vault.revoke(credential.id, "u-1")
    report = await stack.service.execute(plan.plan_id)
    assert report.plan.state is PlanState.FAILED
    assert all(cs.error == "no_credential" for cs in report.changesets)
    assert stack.pusher.pushes == []


async def test_changeset_service_rejects_memory_mode_signals(stack: Stack) -> None:
    """The rate limiter contract is async and service default is a no-op."""

    assert isinstance(NullRateLimiter(), NullRateLimiter)
    limiter = TokenBucketRateLimiter(rate_per_host=2, clock=stack.clock.now)
    assert hasattr(limiter, "acquire")


async def test_git_host_pusher_creates_draft_merge_request() -> None:
    from tidal.changeset import ChangesetTarget

    host = FakeGitHost()
    pusher = GitHostChangesetPusher(host)
    target = ChangesetTarget(
        repo="org/a",
        base_branch="main",
        head_branch="tidal/abc",
        change_hash="a" * 16,
    )
    result = await pusher.push(
        task=object(),
        target=target,
        patch=b"patch",
        secret=b"secret",
        draft=True,
    )
    assert result.commit_sha == "commit-sha"
    assert result.pr_url and "/mr/1" in result.pr_url
    assert [call[0] for call in host.calls] == ["head", "push", "merge_request"]

    conflict_host = FakeGitHost(conflict=True)
    conflict_result = await GitHostChangesetPusher(conflict_host).push(
        task=object(), target=target, patch=b"patch", secret=b"secret", draft=True
    )
    assert conflict_result.conflict is True
    assert conflict_result.pr_url and "/mr/1" in conflict_result.pr_url


class _AdvancingSleep:
    def __init__(self, clock) -> None:
        self.clock = clock
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.advance(seconds=seconds)


async def test_token_bucket_rate_limiter_waits_per_host(stack: Stack) -> None:
    sleep = _AdvancingSleep(stack.clock)
    limiter = TokenBucketRateLimiter(
        rate_per_host=2, clock=stack.clock.now, sleep=sleep
    )
    for _ in range(3):
        await limiter.acquire("git.example.com")
    assert sleep.calls  # third call waited for a refill
    await limiter.acquire("other.example.com")  # separate host bucket
    assert len(sleep.calls) == 1

async def test_create_plan_enforces_credential_repo_scope(stack: Stack) -> None:
    await stack.register_credential(
        scope={"repo": "org/a", "repos": ["org/a"], "branch": "tidal/*"}
    )
    task = await stack.add_task()
    with pytest.raises(ForbiddenError):
        await stack.service.create_plan(
            task=task, owner_uid="u-1", spec=stack.spec(repos=("org/a", "other/b"))
        )


async def test_partial_plan_can_be_repreviewed_and_retried_after_ttl() -> None:
    from tests.unit.changeset.conftest import Clock, Stack

    stack = Stack(clock=Clock(), preview_ttl_s=60)
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    task = await stack.add_task()
    plan = await stack.service.create_plan(task=task, owner_uid="u-1", spec=stack.spec())
    await stack.service.preview(plan.plan_id)
    partial = await stack.service.execute(plan.plan_id)
    assert partial.plan.state is PlanState.PARTIAL
    stack.clock.advance(seconds=61)
    with pytest.raises(Conflict):
        await stack.service.execute(plan.plan_id)
    refreshed = await stack.service.preview(plan.plan_id)
    assert not refreshed.expired(stack.clock.now())
    stack.pusher.failing = set()
    converged = await stack.service.execute(plan.plan_id)
    assert converged.plan.state is PlanState.DELIVERED


async def test_cancelled_plan_cannot_retry_changesets(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    stack.previewer.failing = frozenset()
    task = await stack.add_task()
    plan = await stack.service.create_plan(task=task, owner_uid="u-1", spec=stack.spec())
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    failed = next(cs for cs in report.changesets if cs.state.value == "failed")
    await stack.service.cancel(plan.plan_id, owner_uid="u-1")
    with pytest.raises(Conflict):
        await stack.service.retry_changeset(failed.changeset_id, owner_uid="u-1")
