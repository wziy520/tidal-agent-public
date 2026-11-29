from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tests.conftest import FIXED_NOW, make_task
from tidal.errors import InvalidTransition, ValidationError
from tidal.models import Task, TaskEvent, TaskType
from tidal.statemachine import TaskState


def test_task__construct__defaults():
    task = make_task()
    assert task.state is TaskState.DRAFT
    assert task.priority == 50
    assert task.attempts == 0
    assert task.max_attempts == 3
    assert task.est_cpu == 2.0
    assert task.est_mem_gb == 4.0
    assert task.est_duration_s == 1800
    assert task.is_terminal is False


def test_task__frozen__assignment_rejected():
    task = make_task()
    with pytest.raises(PydanticValidationError):
        task.priority = 99  # type: ignore[misc]


@pytest.mark.parametrize("title", ["", "x" * 201])
def test_task__invalid_title__rejected(title):
    with pytest.raises(PydanticValidationError):
        make_task(title=title)


@pytest.mark.parametrize("priority", [-1, 101])
def test_task__invalid_priority__rejected(priority):
    with pytest.raises(PydanticValidationError):
        make_task(priority=priority)


@pytest.mark.parametrize("field", ["est_cpu", "est_mem_gb", "est_duration_s"])
def test_task__non_positive_resources__rejected(field):
    with pytest.raises(PydanticValidationError):
        make_task(**{field: 0})


def test_task__negative_usage__rejected():
    with pytest.raises(PydanticValidationError):
        make_task(tokens_used=-1)


def test_with_checkpoint__returns_new_object__original_unchanged():
    task = make_task()
    now = FIXED_NOW + timedelta(seconds=10)
    updated = task.with_checkpoint("s3://bucket/ckpt/1", 3, now)
    assert updated is not task
    assert updated.checkpoint_uri == "s3://bucket/ckpt/1"
    assert updated.checkpoint_step == 3
    assert updated.updated_at == now
    assert task.checkpoint_step == 0
    assert task.checkpoint_uri is None


def test_with_checkpoint__negative_step__rejected():
    with pytest.raises(ValidationError):
        make_task().with_checkpoint("s3://x", -1, FIXED_NOW)


def test_with_usage__accumulates__original_unchanged():
    task = make_task(tokens_used=100, cpu_seconds=2.5)
    now = FIXED_NOW + timedelta(seconds=5)
    updated = task.with_usage(50, 1.5, now)
    assert updated.tokens_used == 150
    assert updated.cpu_seconds == pytest.approx(4.0)
    assert updated.updated_at == now
    assert task.tokens_used == 100


def test_with_usage__negative_values__rejected():
    with pytest.raises(ValidationError):
        make_task().with_usage(-1, 0.0, FIXED_NOW)
    with pytest.raises(ValidationError):
        make_task().with_usage(0, -0.1, FIXED_NOW)


def test_transition__draft_to_queued__sets_queued_at_and_event():
    task = make_task()
    now = FIXED_NOW + timedelta(seconds=1)
    updated, event = task.transition(TaskState.QUEUED, now, reason="submit", actor="u-1")
    assert updated.state is TaskState.QUEUED
    assert updated.queued_at == now
    assert updated.updated_at == now
    assert event == TaskEvent(
        task_id=task.id,
        from_state=TaskState.DRAFT,
        to_state=TaskState.QUEUED,
        ts=now,
        reason="submit",
        actor="u-1",
    )


def test_transition__illegal__raises_and_original_unchanged():
    task = make_task()
    with pytest.raises(InvalidTransition):
        task.transition(TaskState.RUNNING, FIXED_NOW)
    assert task.state is TaskState.DRAFT


def test_transition__queued_to_admitted__keeps_attempts():
    queued = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    admitted, _ = queued.transition(TaskState.ADMITTED, FIXED_NOW + timedelta(seconds=1))
    assert admitted.attempts == 0


def test_transition__admitted_to_running__increments_attempts_and_started_at():
    admitted = make_task(state=TaskState.ADMITTED)
    now = FIXED_NOW + timedelta(seconds=2)
    running, _ = admitted.transition(TaskState.RUNNING, now)
    assert running.attempts == 1
    assert running.started_at == now


def test_transition__admitted_back_to_queued__does_not_consume_attempt():
    admitted = make_task(state=TaskState.ADMITTED)
    queued, _ = admitted.transition(TaskState.QUEUED, FIXED_NOW + timedelta(seconds=2))
    assert queued.attempts == 0
    assert queued.finished_at is None


def test_transition__to_terminal__sets_finished_at():
    running = make_task(state=TaskState.RUNNING, started_at=FIXED_NOW, attempts=1)
    now = FIXED_NOW + timedelta(minutes=5)
    succeeded, _ = running.transition(TaskState.SUCCEEDED, now)
    assert succeeded.finished_at == now
    assert succeeded.is_terminal is True


def test_transition__retry_from_failed__clears_finished_at():
    failed = make_task(
        state=TaskState.FAILED, finished_at=FIXED_NOW, attempts=3, max_attempts=3
    )
    queued, _ = failed.transition(TaskState.QUEUED, FIXED_NOW + timedelta(minutes=1))
    assert queued.finished_at is None
    assert queued.attempts == 3


def test_transition__time_moving_backwards__rejected():
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    with pytest.raises(ValidationError):
        task.transition(TaskState.ADMITTED, FIXED_NOW - timedelta(seconds=1))


def test_transition__default_actor__system():
    _, event = make_task().transition(TaskState.QUEUED, FIXED_NOW)
    assert event.actor == "system"


def test_is_terminal__all_states():
    for state in TaskState:
        task = make_task(state=state)
        expected = state.value in {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}
        assert task.is_terminal is expected


def test_task_type__string_values__stable():
    assert {t.value for t in TaskType} == {
        "code_dev",
        "code_eval",
        "review",
        "doc",
        "data",
    }
    assert isinstance(TaskType.CODE_DEV, str)


def test_task__params_not_shared_between_instances():
    first = Task.model_validate(make_task(params={}).model_dump())
    second = Task.model_validate(make_task(params={}).model_dump())
    assert first.params is not second.params


def test_require_aware__naive__validation_error():
    from datetime import datetime

    from tidal.models import require_aware

    with pytest.raises(ValidationError):
        require_aware(datetime(2026, 1, 1, 12, 0))


def test_with_checkpoint__empty_uri__rejected():
    with pytest.raises(ValidationError):
        make_task().with_checkpoint("", 1, FIXED_NOW)
