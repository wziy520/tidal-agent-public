from __future__ import annotations

import pytest

from tidal.errors import InvalidTransition
from tidal.statemachine import TERMINAL, TRANSITIONS, TaskState, validate_transition

LEGAL_EDGES = [
    (TaskState.DRAFT, TaskState.QUEUED),
    (TaskState.DRAFT, TaskState.CANCELLED),
    (TaskState.QUEUED, TaskState.ADMITTED),
    (TaskState.QUEUED, TaskState.CANCELLED),
    (TaskState.QUEUED, TaskState.EXPIRED),
    (TaskState.ADMITTED, TaskState.RUNNING),
    (TaskState.ADMITTED, TaskState.QUEUED),
    (TaskState.ADMITTED, TaskState.FAILED),
    (TaskState.ADMITTED, TaskState.CANCELLED),
    (TaskState.CHECKPOINTED, TaskState.CANCELLED),
    (TaskState.PREEMPTED, TaskState.CANCELLED),
    (TaskState.RUNNING, TaskState.CHECKPOINTED),
    (TaskState.RUNNING, TaskState.SUCCEEDED),
    (TaskState.RUNNING, TaskState.FAILED),
    (TaskState.RUNNING, TaskState.CANCELLED),
    (TaskState.RUNNING, TaskState.PREEMPTED),
    (TaskState.CHECKPOINTED, TaskState.PREEMPTED),
    (TaskState.CHECKPOINTED, TaskState.RUNNING),
    (TaskState.CHECKPOINTED, TaskState.FAILED),
    (TaskState.PREEMPTED, TaskState.QUEUED),
    (TaskState.PREEMPTED, TaskState.FAILED),
    (TaskState.FAILED, TaskState.QUEUED),
    (TaskState.EXPIRED, TaskState.QUEUED),
]


@pytest.mark.parametrize(("current", "target"), LEGAL_EDGES)
def test_validate_transition__legal_edge__allowed(current, target):
    validate_transition(current, target)
    assert target in TRANSITIONS[current]


def test_transitions__include_every_state__complete():
    assert set(TRANSITIONS) == set(TaskState)


def test_transitions__only_known_states__subset():
    for targets in TRANSITIONS.values():
        assert targets <= set(TaskState)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (current, target)
        for current in TaskState
        for target in TaskState
        if target not in TRANSITIONS[current]
    ],
)
def test_validate_transition__illegal_edge__raises(current, target):
    with pytest.raises(InvalidTransition) as excinfo:
        validate_transition(current, target)
    message = str(excinfo.value)
    assert current.value in message
    assert target.value in message


def test_terminal__exact_membership():
    assert frozenset(
        {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.EXPIRED}
    ) == TERMINAL


def test_succeeded__no_outgoing_edges__terminal():
    assert TRANSITIONS[TaskState.SUCCEEDED] == frozenset()


def test_cancelled__no_outgoing_edges__terminal():
    assert TRANSITIONS[TaskState.CANCELLED] == frozenset()


@pytest.mark.parametrize(
    "state", [state for state in TaskState if state not in TERMINAL]
)
def test_every_non_terminal_state__cancel_allowed(state):
    """D-012: user cancel must be effective from every non-terminal state."""

    validate_transition(state, TaskState.CANCELLED)
    assert TaskState.CANCELLED in TRANSITIONS[state]


def test_failed__queued__manual_retry_allowed():
    validate_transition(TaskState.FAILED, TaskState.QUEUED)


def test_expired__queued__reschedule_allowed():
    validate_transition(TaskState.EXPIRED, TaskState.QUEUED)


def test_succeeded__back_to_queued__rejected():
    with pytest.raises(InvalidTransition):
        validate_transition(TaskState.SUCCEEDED, TaskState.QUEUED)


def test_task_state__string_values__stable():
    assert TaskState.DRAFT.value == "DRAFT"
    assert TaskState.CHECKPOINTED.value == "CHECKPOINTED"
    assert isinstance(TaskState.DRAFT, str)