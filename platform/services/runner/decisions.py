"""Pure terminal-state decisions for Job observations (spec 02 section 2.3).

Kept separate from the reconciler so the exit-code matrix is exhaustively unit
tested without any async fixtures or Kubernetes types.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from services.runner.retry import RetryPolicy, RngLike
from tidal.statemachine import TaskState

RUNNING = TaskState.RUNNING
CHECKPOINTED = TaskState.CHECKPOINTED
PREEMPTED = TaskState.PREEMPTED
QUEUED = TaskState.QUEUED
SUCCEEDED = TaskState.SUCCEEDED
FAILED = TaskState.FAILED
ORPHAN_EXIT = -1


@dataclass(frozen=True)
class TerminalPlan:
    chain: tuple[TaskState, ...]
    error: str | None = None
    retry_after_s: int | None = None
    counts_preemption: bool = False
    collect_artifacts: bool = False
    delete_job: bool = False


def _retry_plan(
    attempts: int,
    policy: RetryPolicy,
    rng: RngLike,
    *,
    error: str | None = None,
) -> TerminalPlan:
    if policy.can_retry(attempts):
        # The frozen contract has no RUNNING -> QUEUED edge, so a retryable
        # failure records FAILED first and then requeues (FAILED -> QUEUED).
        return TerminalPlan(
            chain=(FAILED, QUEUED),
            error=error,
            retry_after_s=policy.delay_for(attempts, rng),
            delete_job=True,
        )
    return TerminalPlan(chain=(FAILED,), error="retry_exhausted")


def _preemption_plan(
    has_checkpoint: bool, preemptions: int, max_preemptions: int
) -> TerminalPlan:
    if not has_checkpoint:
        return TerminalPlan(chain=(FAILED,), error="checkpoint_missing")
    if preemptions >= max_preemptions:
        return TerminalPlan(
            chain=(CHECKPOINTED, PREEMPTED, FAILED),
            error="preemption_budget_exhausted",
            delete_job=True,
        )
    return TerminalPlan(
        chain=(CHECKPOINTED, PREEMPTED, QUEUED),
        counts_preemption=True,
        delete_job=True,
    )


def decide_terminal(
    *,
    exit_code: int | None,
    reason: str | None,
    disrupted: bool,
    has_checkpoint: bool,
    attempts: int,
    max_attempts: int,
    preemptions: int,
    max_preemptions: int,
    retry_policy: RetryPolicy,
    rng: RngLike,
    deadline_exceeded: bool = False,
) -> TerminalPlan:
    """Map one Pod observation to the exact state chain of spec 02 section 2.3."""

    if deadline_exceeded:
        return TerminalPlan(chain=(FAILED,), error="deadline_exceeded")
    if reason is not None and "oom" in reason.lower():
        return TerminalPlan(chain=(FAILED,), error="oom_killed")
    if exit_code == 0:
        return TerminalPlan(chain=(SUCCEEDED,), collect_artifacts=True)
    preemption = _preemption_plan(has_checkpoint, preemptions, max_preemptions)
    if exit_code == 77:
        # Approval gate suspension: requeue at the checkpoint without spending
        # the preemption budget, otherwise ten fast suspensions would fail the
        # task before a human reviewer could sign it.
        if not has_checkpoint:
            return TerminalPlan(chain=(FAILED,), error="checkpoint_missing")
        return TerminalPlan(
            chain=(CHECKPOINTED, PREEMPTED, QUEUED),
            error="approval_pending",
            delete_job=True,
        )
    if exit_code == 75:
        return preemption
    policy = replace(retry_policy, max_attempts=max_attempts)
    if exit_code == 76:
        # P2-3: exit 76 (runtime timeout) is retryable in the scheduler's exit
        # matrix; the runner must route it the same way instead of a dead
        # non-retryable terminal.
        return _retry_plan(attempts, policy, rng, error="runtime_timeout")
    if exit_code == 1:
        return TerminalPlan(chain=(FAILED,), error="runtime_failure")
    if exit_code == 2:
        return _retry_plan(attempts, policy, rng)
    if exit_code == 143:
        return preemption if has_checkpoint else _retry_plan(attempts, policy, rng)
    if exit_code == 137:
        if has_checkpoint and disrupted:
            return preemption
        return _retry_plan(attempts, policy, rng)
    if exit_code is None:
        if disrupted and has_checkpoint:
            return preemption
        return _retry_plan(attempts, policy, rng)
    return _retry_plan(attempts, policy, rng)


def extract_exit_code(
    pods: list[Mapping[str, Any]],
) -> tuple[int | None, str | None]:
    """Return ``(exitCode, reason)`` from terminated container statuses."""

    for pod in pods:
        statuses = pod.get("status", {}).get("containerStatuses", [])
        for status in statuses:
            terminated = status.get("state", {}).get("terminated")
            if terminated is None:
                continue
            code = terminated.get("exitCode")
            reason = terminated.get("reason")
            if isinstance(code, int):
                return code, str(reason) if reason else None
    return None, None


def _conditions(job: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list(job.get("status", {}).get("conditions", []))


def failed_reason(job: Mapping[str, Any]) -> str | None:
    for condition in _conditions(job):
        if condition.get("type") == "Failed" and condition.get("status") == "True":
            reason = condition.get("reason")
            return str(reason) if reason else None
    return None


def is_complete(job: Mapping[str, Any]) -> bool:
    return any(
        condition.get("type") == "Complete" and condition.get("status") == "True"
        for condition in _conditions(job)
    )


def is_failed(job: Mapping[str, Any]) -> bool:
    return any(
        condition.get("type") == "Failed" and condition.get("status") == "True"
        for condition in _conditions(job)
    )


def is_disrupted(
    job: Mapping[str, Any], pods: list[Mapping[str, Any]]
) -> bool:
    if failed_reason(job) == "DisruptionTarget":
        return True
    for pod in pods:
        for condition in pod.get("status", {}).get("conditions", []):
            if condition.get("type") == "DisruptionTarget":
                return True
    return False