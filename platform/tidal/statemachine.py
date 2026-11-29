"""Task state machine (frozen contract, 01a-domain-contract.md section 1).

The transition table is the single source of truth for every service.  The
module self-checks at import time so a newly added state cannot be forgotten.
"""

from __future__ import annotations

from enum import Enum

from tidal.errors import InvalidTransition


class TaskState(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    DRAFT = "DRAFT"
    QUEUED = "QUEUED"
    ADMITTED = "ADMITTED"
    RUNNING = "RUNNING"
    CHECKPOINTED = "CHECKPOINTED"
    PREEMPTED = "PREEMPTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.DRAFT: frozenset({TaskState.QUEUED, TaskState.CANCELLED}),
    TaskState.QUEUED: frozenset(
        {TaskState.ADMITTED, TaskState.CANCELLED, TaskState.EXPIRED}
    ),
    # ADMITTED -> QUEUED is the admission rollback path.
    # D-012: user cancellation is valid from every non-terminal state.
    TaskState.ADMITTED: frozenset(
        {TaskState.RUNNING, TaskState.QUEUED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.CHECKPOINTED,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.PREEMPTED,
        }
    ),
    # CHECKPOINTED -> RUNNING is the resume-from-checkpoint path.
    TaskState.CHECKPOINTED: frozenset(
        {TaskState.PREEMPTED, TaskState.RUNNING, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.PREEMPTED: frozenset(
        {TaskState.QUEUED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.SUCCEEDED: frozenset(),
    TaskState.FAILED: frozenset({TaskState.QUEUED}),  # manual retry
    TaskState.CANCELLED: frozenset(),
    TaskState.EXPIRED: frozenset({TaskState.QUEUED}),  # reschedule
}

TERMINAL: frozenset[TaskState] = frozenset(
    {
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.EXPIRED,
    }
)


def validate_transition(current: TaskState, to: TaskState) -> None:
    """Raise :class:`InvalidTransition` unless ``current -> to`` is legal."""

    if to not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(current, to)


def _self_check() -> None:
    states = set(TaskState)
    if set(TRANSITIONS) != states:
        raise RuntimeError("TRANSITIONS must define an entry for every TaskState")
    for source, targets in TRANSITIONS.items():
        if not isinstance(targets, frozenset):
            raise RuntimeError(f"TRANSITIONS[{source}] must be a frozenset")
        if not targets <= states:
            raise RuntimeError(f"TRANSITIONS[{source}] contains unknown states")
    if not states >= TERMINAL:
        raise RuntimeError("TERMINAL contains unknown states")


_self_check()