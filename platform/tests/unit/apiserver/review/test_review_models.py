"""Frozen review/feedback domain models (Spec 15 §1/§2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.errors import ValidationError
from tidal.models import (
    FeedbackRecord,
    ReviewAction,
    ReviewItem,
    Task,
    TaskType,
)
from tidal.statemachine import TaskState

NOW = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)


def make_task(**overrides) -> Task:
    values = {
        "id": "t-1",
        "tenant_id": "tenant-1",
        "owner_uid": "u-1",
        "task_type": TaskType.REVIEW,
        "title": "review the change",
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return Task(**values)


def make_item(**overrides) -> ReviewItem:
    values = {
        "id": "i-1",
        "tenant_id": "tenant-1",
        "owner_uid": "u-1",
        "task_id": "t-1",
        "task_type": TaskType.REVIEW,
        "title": "review the change",
        "risk_level": "medium",
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return ReviewItem(**values)


def test_task_with_review_returns_a_new_copy():
    task = make_task()
    decided = task.with_review("adopted", NOW, adopted_at=NOW)
    assert decided is not task
    assert task.review_state is None and task.adopted_at is None
    assert decided.review_state == "adopted"
    assert decided.adopted_at == NOW
    assert decided.updated_at == NOW


def test_task_with_review_rejects_unknown_state_and_backwards_clock():
    task = make_task()
    with pytest.raises(ValidationError):
        task.with_review("shipped", NOW)
    earlier = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        task.with_review("adopted", earlier)


def test_task_adopted_at_must_be_timezone_aware():
    with pytest.raises(PydanticValidationError):
        make_task(adopted_at=datetime(2026, 11, 20, 13, 0))


def test_review_item_is_frozen_and_validates_values():
    item = make_item()
    with pytest.raises(PydanticValidationError):
        item.state = "rejected"  # type: ignore[misc]
    with pytest.raises(PydanticValidationError):
        make_item(risk_level="critical")
    with pytest.raises(PydanticValidationError):
        make_item(state="shipped")


def test_review_item_with_decision_is_a_copy():
    item = make_item()
    decided = item.with_decision(
        "rejected", NOW, rejected_at=NOW, rejection_feedback="wrong file"
    )
    assert item.state == "pending"
    assert decided.state == "rejected"
    assert decided.rejected_at == NOW
    assert decided.rejection_feedback == "wrong file"
    with pytest.raises(ValidationError):
        item.with_decision("pending", NOW)


def test_review_action_freezes_the_decision_trail():
    action = ReviewAction(
        id="a-1",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_id="t-1",
        actor_uid="u-1",
        action="adopt_with_edits",
        edited_artifact="diff --git a b",
        created_at=NOW,
    )
    assert action.action == "adopt_with_edits"
    with pytest.raises(PydanticValidationError):
        action.action = "reject"  # type: ignore[misc]
    with pytest.raises(PydanticValidationError):
        ReviewAction(
            id="a-2",
            tenant_id="tenant-1",
            owner_uid="u-1",
            task_id="t-1",
            actor_uid="u-1",
            action="merge",
            created_at=NOW,
        )


def test_feedback_record_requires_content_and_bounds():
    record = FeedbackRecord(
        id="f-1",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_id="t-1",
        suggestions="more tests",
        created_at=NOW,
    )
    assert record.quality_rating is None
    with pytest.raises(PydanticValidationError):
        FeedbackRecord(
            id="f-2",
            tenant_id="tenant-1",
            owner_uid="u-1",
            task_id="t-1",
            suggestions="   ",
            created_at=NOW,
        )
    with pytest.raises(PydanticValidationError):
        FeedbackRecord(
            id="f-3",
            tenant_id="tenant-1",
            owner_uid="u-1",
            task_id="t-1",
            quality_rating=6,
            created_at=NOW,
        )


def test_review_state_flows_do_not_mutate_terminal_state():
    task = make_task(state=TaskState.SUCCEEDED, finished_at=NOW)
    adopted = task.with_review("adopted", NOW, adopted_at=NOW)
    # Review is a post-terminal annotation; the task state machine is intact.
    assert adopted.state is TaskState.SUCCEEDED
    assert adopted.finished_at == NOW