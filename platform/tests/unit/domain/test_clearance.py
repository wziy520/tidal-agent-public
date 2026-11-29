"""Clearance floor, reviewer separation and adoption distribution policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tidal.clearance import (
    can_decide_review,
    can_view_review,
    effective_clearance,
    enforce_clearance_floor,
    normalise_adoption_distribution,
    requires_independent_review,
    resolve_clearance,
    resolve_reviewer,
    select_org_reviewer,
)
from tidal.errors import ValidationError
from tidal.models import TaskType
from tidal.org import Membership

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


def _member(uid: str, title: str = "", *, active: bool = True) -> Membership:
    return Membership(
        uid=uid,
        org_unit_id="dept-a",
        title=title,
        valid_from=NOW - timedelta(days=30),
        status="active" if active else "terminated",
    )


def test_resolve_clearance_takes_the_highest_floor():
    assert resolve_clearance(requested="L1") == "L2"  # baseline
    assert resolve_clearance(requested="L4", workflow="L3") == "L4"
    assert resolve_clearance(workflow="L3") == "L3"
    assert (
        resolve_clearance(template_sensitivity="confidential", requested="L2")
        == "L3"
    )


def test_enforce_clearance_floor_rejects_downgrades():
    assert enforce_clearance_floor(None, "L3") == "L3"
    assert enforce_clearance_floor("L4", "L3") == "L4"
    with pytest.raises(ValidationError, match="must not be lower"):
        enforce_clearance_floor("L2", "L3")


def test_invalid_clearance_fails_closed():
    with pytest.raises(ValidationError, match="L1..L4"):
        resolve_clearance(requested="secret")


def test_effective_clearance_never_downgrades_the_abac_level():
    assert effective_clearance(clearance="L2", data_level="L3") == "L3"
    assert effective_clearance(clearance="L4", data_level="L2") == "L4"


def test_legacy_high_clearance_rows_without_reviewer_stay_owner_reviewable():
    assert can_decide_review(
        clearance="L3", owner_uid="u1", reviewer_uid=None, actor_uid="u1"
    )
    assert not can_decide_review(
        clearance="L3", owner_uid="u1", reviewer_uid=None, actor_uid="other"
    )


def test_requires_independent_review_from_l3():
    assert not requires_independent_review("L2")
    assert requires_independent_review("L3")
    assert requires_independent_review("L4")


def test_resolve_reviewer_defaults_to_tenant_owner():
    assert (
        resolve_reviewer(clearance="L3", owner_uid="u1", tenant_owner_uid="owner")
        == "owner"
    )
    assert resolve_reviewer(clearance="L2", owner_uid="u1") is None


def test_resolve_reviewer_rejects_self_review():
    with pytest.raises(ValidationError, match="independent reviewer"):
        resolve_reviewer(clearance="L3", owner_uid="u1", tenant_owner_uid="u1")
    with pytest.raises(ValidationError, match="other than the owner"):
        resolve_reviewer(clearance="L4", owner_uid="u1", requested="u1")


def test_select_org_reviewer_prefers_titled_active_peers():
    reviewer = select_org_reviewer(
        [
            _member("u-owner"),
            _member("u-peer", "工程师"),
            _member("u-lead", "数据 owner"),
            _member("u-inactive", "审核人", active=False),
        ],
        owner_uid="u-owner",
        now=NOW,
    )
    assert reviewer == "u-lead"


def test_select_org_reviewer_falls_back_to_deterministic_peer():
    reviewer = select_org_reviewer(
        [_member("u-b"), _member("u-a"), _member("u-owner")],
        owner_uid="u-owner",
        now=NOW,
    )
    assert reviewer == "u-a"


def test_resolve_reviewer_uses_directory_candidate_before_tenant_owner():
    assert (
        resolve_reviewer(
            clearance="L3",
            owner_uid="u1",
            tenant_owner_uid="owner",
            org_reviewer_uid="dept-reviewer",
        )
        == "dept-reviewer"
    )
    # An explicit reviewer still wins over the directory.
    assert (
        resolve_reviewer(
            clearance="L3",
            owner_uid="u1",
            requested="hand-picked",
            org_reviewer_uid="dept-reviewer",
        )
        == "hand-picked"
    )


def test_review_visibility_and_decision_rules():
    assert can_view_review(
        clearance="L3", owner_uid="u1", reviewer_uid="rev", actor_uid="u1"
    )
    assert can_view_review(
        clearance="L3", owner_uid="u1", reviewer_uid="rev", actor_uid="rev"
    )
    assert not can_view_review(
        clearance="L3", owner_uid="u1", reviewer_uid="rev", actor_uid="other"
    )
    assert not can_decide_review(
        clearance="L3", owner_uid="u1", reviewer_uid="rev", actor_uid="u1"
    )
    assert can_decide_review(
        clearance="L3", owner_uid="u1", reviewer_uid="rev", actor_uid="rev"
    )
    assert can_decide_review(
        clearance="L2", owner_uid="u1", reviewer_uid=None, actor_uid="u1"
    )


def test_l2_file_task_keeps_auto_sync_default():
    targets = normalise_adoption_distribution(
        clearance="L2",
        task_type=TaskType.DOC,
        file_task_types={TaskType.DOC, TaskType.DATA},
        default_file_prefix="adopted/t1",
    )
    assert targets == [{"kind": "file_sync", "path_prefix": "adopted/t1"}]


def test_l3_file_task_is_not_auto_synced():
    targets = normalise_adoption_distribution(
        clearance="L3",
        task_type=TaskType.DOC,
        file_task_types={TaskType.DOC, TaskType.DATA},
        default_file_prefix="adopted/t1",
    )
    assert targets == []


def test_l4_rejects_export_targets():
    with pytest.raises(ValidationError, match="L4"):
        normalise_adoption_distribution(
            clearance="L4",
            task_type=TaskType.DOC,
            file_task_types={TaskType.DOC},
            existing=[{"kind": "file_sync", "path_prefix": "x"}],
        )


def test_git_push_adoption_is_forced_mr_only():
    targets = normalise_adoption_distribution(
        clearance="L2",
        task_type=TaskType.CODE_DEV,
        file_task_types={TaskType.DOC},
        existing=[
            {
                "kind": "git_push",
                "host": "git.example.com",
                "repo": "org/repo",
                "branch": "main",
                "create_mr": False,
            }
        ],
    )
    assert targets[0]["create_mr"] is True