"""Reconcile polls PR state, converges and never creates duplicates (E4-T5)."""

from __future__ import annotations

import pytest

from services.distributor.changeset import MemoryChangesetStore
from services.distributor.reconcile import ChangesetReconciler
from tests.unit.changeset.conftest import Clock, FakeNotifier, Stack
from tidal.changeset import (
    ChangesetState,
    DistributionPlan,
    PlanState,
    changeset_id_for,
)
from tidal.errors import NotFound


class FakeStatusSource:
    def __init__(self, statuses: dict[str, str | None]) -> None:
        self.statuses = statuses
        self.calls: list[tuple[str, str]] = []

    async def status(self, *, repo: str, pr_url: str) -> str | None:
        self.calls.append((repo, pr_url))
        if repo in self.statuses:
            return self.statuses[repo]
        raise RuntimeError("host down")


async def _open_plan(stack: Stack, *, repos: tuple[str, ...] | None = None):
    await stack.register_credential()
    stack.repos = repos or ("org/a", "org/b", "org/c")
    task = await stack.add_task()
    plan = await stack.service.create_plan(
        task=task, owner_uid="u-1", spec=stack.spec()
    )
    await stack.service.preview(plan.plan_id)
    report = await stack.service.execute(plan.plan_id)
    return plan, report


async def test_reconcile_converges_merged_and_closed(stack: Stack) -> None:
    plan, _report = await _open_plan(stack)
    source = FakeStatusSource(
        {"org/a": "merged", "org/b": "closed", "org/c": "open"}
    )
    reconciler = ChangesetReconciler(
        stack.store,
        source,
        clock=stack.clock.now,
        audit=stack.audit,
    )
    report = await reconciler.reconcile_plan(plan.plan_id)
    assert (report.checked, report.merged, report.closed) == (3, 1, 1)
    assert report.still_open == 1
    assert report.errors == 0
    states = {cs.repo: cs.state for cs in await stack.store.changesets(plan.plan_id)}
    assert states["org/a"] is ChangesetState.MERGED
    assert states["org/b"] is ChangesetState.CLOSED
    assert states["org/c"] is ChangesetState.OPEN

    # Second run is idempotent: terminal changesets are not polled again.
    source.calls.clear()
    second = await reconciler.reconcile_plan(plan.plan_id)
    assert [repo for repo, _ in source.calls] == ["org/c"]
    assert second.merged == second.closed == 0
    assert second.still_open == 1


async def test_reconcile_never_reopens_or_duplicates(stack: Stack) -> None:
    plan, _report = await _open_plan(stack)
    pushes_before = len(stack.pusher.pushes)
    source = FakeStatusSource({"org/a": "merged"})
    reconciler = ChangesetReconciler(stack.store, source, clock=stack.clock.now)
    await reconciler.reconcile_plan(plan.plan_id)
    assert len(stack.pusher.pushes) == pushes_before
    # Plan state stays delivered/partial; reconcile only moves changesets.
    assert (await stack.service.get_plan(plan.plan_id)).state is PlanState.DELIVERED


async def test_reconcile_counts_errors_without_failing_plan(stack: Stack) -> None:
    plan, _report = await _open_plan(stack, repos=("org/a", "org/b"))
    source = FakeStatusSource({"org/a": "merged"})
    reconciler = ChangesetReconciler(stack.store, source, clock=stack.clock.now)
    report = await reconciler.reconcile_plan(plan.plan_id)
    assert report.errors == 1
    assert report.merged == 1
    states = {cs.repo: cs.state for cs in await stack.store.changesets(plan.plan_id)}
    assert states["org/b"] is ChangesetState.OPEN


async def test_stale_partial_plan_alerts_owner(stack: Stack) -> None:
    await stack.register_credential()
    stack.pusher.failing = {"org/b"}
    task = await stack.add_task()
    plan = await stack.service.create_plan(task=task, owner_uid="u-1", spec=stack.spec())
    await stack.service.preview(plan.plan_id)
    partial = await stack.service.execute(plan.plan_id)
    assert partial.plan.state is PlanState.PARTIAL
    stack.clock.advance(seconds=86_401)
    notifier = FakeNotifier()
    reconciler = ChangesetReconciler(
        stack.store,
        FakeStatusSource({}),
        clock=stack.clock.now,
        notifier=notifier,
        audit=stack.audit,
        stale_after_s=86_400,
    )
    report = await reconciler.reconcile_plan(plan.plan_id)
    assert report.stale is True
    assert notifier.calls[-1][1] == "changeset.partial_stale"
    assert notifier.calls[-1][2]["plan_id"] == plan.plan_id


async def test_unknown_plan_raises_not_found() -> None:
    reconciler = ChangesetReconciler(
        MemoryChangesetStore(), FakeStatusSource({}), clock=Clock().now
    )
    with pytest.raises(NotFound):
        await reconciler.reconcile_plan("missing")


def test_changeset_id_is_deterministic() -> None:
    a = changeset_id_for("p" * 32, "org/a", "main", "a" * 16)
    b = changeset_id_for("p" * 32, "org/a", "main", "a" * 16)
    assert a == b and len(a) == 32


def test_plan_model_carries_no_secret_fields() -> None:
    fields = set(DistributionPlan.model_fields)
    assert "secret" not in fields and "params" not in fields