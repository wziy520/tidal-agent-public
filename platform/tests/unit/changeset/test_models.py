"""Changeset/plan state machine and batch-spec validation (E4-T1/T2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.changeset import (
    MAX_CHANGESET_ATTEMPTS,
    BatchSpec,
    Changeset,
    ChangesetState,
    ChangesetTarget,
    DistributionPlan,
    PlanState,
    build_targets,
    change_hash_for,
    changeset_id_for,
    plan_id_for,
    render_head_branch,
    select_git_credential,
    validate_change_source,
)
from tidal.distribution import Credential, CredentialPurpose
from tidal.errors import InvalidTransition, TidalError, ValidationError

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _target(**overrides) -> ChangesetTarget:
    data = {
        "repo": "org/repo",
        "base_branch": "main",
        "head_branch": "tidal/change-1",
        "change_hash": "a" * 16,
        "draft": True,
    }
    data.update(overrides)
    return ChangesetTarget(**data)


def _plan(**overrides) -> DistributionPlan:
    targets = (_target(),)
    data = {
        "plan_id": "p" * 32,
        "task_id": "t" * 32,
        "owner_uid": "u-1",
        "targets": targets,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return DistributionPlan(**data)


def _changeset(**overrides) -> Changeset:
    data = {
        "changeset_id": "c" * 32,
        "plan_id": "p" * 32,
        "repo": "org/repo",
        "base_branch": "main",
        "head_branch": "tidal/change-1",
        "updated_at": NOW,
    }
    data.update(overrides)
    return Changeset(**data)


class TestTargetValidation:
    def test_accepts_valid_target(self) -> None:
        assert _target().repo == "org/repo"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"repo": "org/../etc"},
            {"repo": "https://evil.example/repo"},
            {"base_branch": "-evil"},
            {"base_branch": "a..b"},
            {"head_branch": "bad branch"},
            {"head_branch": "main"},
            {"change_hash": "XYZ"},
            {"change_hash": "abcd"},
        ],
    )
    def test_rejects_invalid_targets(self, overrides) -> None:
        with pytest.raises((ValueError, TidalError, PydanticValidationError)):
            _target(**overrides)


class TestPlanStateMachine:
    def test_full_success_path(self) -> None:
        plan = _plan()
        steps = [
            PlanState.PREVIEWING,
            PlanState.PREVIEWED,
            PlanState.EXECUTING,
            PlanState.DELIVERED,
        ]
        now = NOW
        for state in steps:
            now = now + timedelta(seconds=1)
            plan = plan.transition(state, now)
        assert plan.state is PlanState.DELIVERED

    def test_partial_then_retry_converges(self) -> None:
        plan = _plan()
        now = NOW
        for state in (
            PlanState.PREVIEWING,
            PlanState.PREVIEWED,
            PlanState.EXECUTING,
            PlanState.PARTIAL,
            PlanState.EXECUTING,
            PlanState.DELIVERED,
        ):
            now = now + timedelta(seconds=1)
            plan = plan.transition(state, now)
        assert plan.state is PlanState.DELIVERED

    def test_terminal_states_are_frozen(self) -> None:
        plan = _plan(state=PlanState.DELIVERED)
        with pytest.raises(InvalidTransition):
            plan.transition(PlanState.EXECUTING, NOW + timedelta(seconds=1))

    def test_cancel_only_before_execution_completes(self) -> None:
        plan = _plan(state=PlanState.PREVIEWED)
        assert (
            plan.transition(PlanState.CANCELLED, NOW + timedelta(seconds=1)).state
            is PlanState.CANCELLED
        )
        executing = _plan(state=PlanState.EXECUTING)
        with pytest.raises(InvalidTransition):
            executing.transition(PlanState.CANCELLED, NOW + timedelta(seconds=1))

    def test_clock_must_not_move_backwards(self) -> None:
        with pytest.raises(ValidationError):
            _plan().transition(PlanState.PREVIEWING, NOW - timedelta(seconds=1))

    def test_duplicate_targets_rejected(self) -> None:
        with pytest.raises((ValueError, TidalError, PydanticValidationError)):
            _plan(targets=(_target(), _target()))

    def test_plan_is_frozen(self) -> None:
        plan = _plan()
        with pytest.raises(PydanticValidationError):
            plan.state = PlanState.PARTIAL  # type: ignore[misc]


class TestChangesetStateMachine:
    def test_execute_to_open_records_attempt(self) -> None:
        cs = _changeset(state=ChangesetState.QUEUED)
        executing = cs.transition(ChangesetState.EXECUTING, NOW + timedelta(seconds=1))
        assert executing.attempts == 1
        opened = executing.transition(
            ChangesetState.OPEN,
            NOW + timedelta(seconds=2),
            pr_url="https://git.example.com/org/repo/-/merge_requests/1",
            commit_sha="deadbeef",
        )
        assert opened.state is ChangesetState.OPEN
        assert opened.pr_url and opened.commit_sha == "deadbeef"

    def test_retry_budget(self) -> None:
        cs = _changeset(state=ChangesetState.QUEUED)
        now = NOW
        for _ in range(MAX_CHANGESET_ATTEMPTS):
            now = now + timedelta(seconds=1)
            cs = cs.transition(ChangesetState.EXECUTING, now)
            now = now + timedelta(seconds=1)
            cs = cs.transition(ChangesetState.FAILED, now, error="boom")
            now = now + timedelta(seconds=1)
            cs = cs.transition(ChangesetState.QUEUED, now)
        with pytest.raises(InvalidTransition):
            cs.transition(ChangesetState.EXECUTING, now + timedelta(seconds=1))

    def test_failed_requires_error(self) -> None:
        cs = _changeset(state=ChangesetState.EXECUTING)
        with pytest.raises(ValidationError):
            cs.transition(ChangesetState.FAILED, NOW + timedelta(seconds=1))

    def test_open_requires_a_result(self) -> None:
        cs = _changeset(state=ChangesetState.EXECUTING)
        with pytest.raises(ValidationError):
            cs.transition(ChangesetState.OPEN, NOW + timedelta(seconds=1))

    def test_merged_and_closed_are_terminal(self) -> None:
        open_cs = _changeset(
            state=ChangesetState.OPEN, pr_url="https://git.example.com/pr/1"
        )
        merged = open_cs.transition(ChangesetState.MERGED, NOW + timedelta(seconds=1))
        with pytest.raises(InvalidTransition):
            merged.transition(ChangesetState.OPEN, NOW + timedelta(seconds=2))


class TestBatchSpec:
    def _spec(self, **overrides) -> BatchSpec:
        data = {
            "repos": ("org/a", "org/b"),
            "base_branch": "main",
            "head_branch_template": "tidal/{task_id}/{repo_name}",
            "change_source": "artifact:patch.diff",
            "draft": True,
            "max_targets": 500,
            "rate_limit_per_host": 10,
        }
        data.update(overrides)
        return BatchSpec(**data)

    def test_valid_spec(self) -> None:
        spec = self._spec()
        assert spec.version == "v1"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"unknown_field": True},
            {"version": "v2"},
            {"repos": ()},
            {"repos": ("org/a", "org/a")},
            {"base_branch": "-bad"},
            {"head_branch_template": "tidal/{unknown}"},
            {"head_branch_template": "../escape"},
            {"change_source": "script: rm -rf /"},
            {"change_source": "artifact:../../etc/passwd"},
            {"change_source": "artifact:patch.diff; rm -rf /"},
            {"max_targets": 501},
            {"rate_limit_per_host": 0},
            {"rate_limit_per_host": 101},
        ],
    )
    def test_invalid_spec_rejected(self, overrides) -> None:
        with pytest.raises((ValueError, TidalError, PydanticValidationError)):
            self._spec(**overrides)

    def test_more_repos_than_max_targets_rejected(self) -> None:
        with pytest.raises((ValueError, TidalError, PydanticValidationError)):
            self._spec(repos=("org/a", "org/b"), max_targets=1)

    def test_change_source_rules(self) -> None:
        assert validate_change_source("artifact:patch.diff")
        assert validate_change_source("files:reports/out.json")
        for bad in ("script:x", "/bin/sh", "artifact:", "artifact:a\nrm", ""):
            with pytest.raises(ValidationError):
                validate_change_source(bad)

    def test_branch_template_placeholders(self) -> None:
        rendered = render_head_branch(
            "tidal/{task_id}/{repo_name}",
            repo="org/repo",
            task_id="t" * 32,
            change_hash="a" * 16,
        )
        assert rendered == "tidal/tttttttt/repo"
        with pytest.raises(ValidationError):
            render_head_branch(
                "tidal/{nope}", repo="org/repo", task_id="t", change_hash="a" * 16
            )

    def test_build_targets_is_deterministic(self) -> None:
        spec = self._spec()
        first = build_targets(task_id="t" * 32, spec=spec, title="Upgrade deps")
        second = build_targets(task_id="t" * 32, spec=spec, title="Upgrade deps")
        assert first == second
        assert [target.repo for target in first] == ["org/a", "org/b"]
        assert all(target.draft for target in first)
        assert change_hash_for("t" * 32, spec.change_source) == first[0].change_hash
        assert changeset_id_for(plan_id_for("t" * 32, first), "org/a", "main", first[0].change_hash)


def _credential(**overrides) -> Credential:
    data = {
        "id": "cred-1",
        "owner_uid": "u-1",
        "purpose": CredentialPurpose.GIT_PUSH,
        "host": "git.example.com",
        "scope": {"repo": "org/*", "branch": "tidal/*"},
        "created_at": NOW,
    }
    data.update(overrides)
    return Credential(**data)


class TestCredentialSelection:
    def test_wildcard_scope_matches(self) -> None:
        credential = select_git_credential([_credential()], "org/repo", NOW)
        assert credential is not None and credential.id == "cred-1"

    def test_empty_scope_is_default_deny(self) -> None:
        assert select_git_credential([_credential(scope={})], "org/repo", NOW) is None

    def test_expired_and_wrong_purpose_are_ignored(self) -> None:
        assert (
            select_git_credential(
                [_credential(expires_at=NOW - timedelta(seconds=1))], "org/repo", NOW
            )
            is None
        )
        assert (
            select_git_credential(
                [_credential(purpose=CredentialPurpose.GIT_CLONE)], "org/repo", NOW
            )
            is None
        )

    def test_out_of_scope_repo_rejected(self) -> None:
        assert select_git_credential([_credential()], "other/repo", NOW) is None

    def test_credentials_are_chosen_deterministically(self) -> None:
        older = _credential(id="a", created_at=NOW)
        newer = _credential(id="b", created_at=NOW + timedelta(seconds=1))
        chosen = select_git_credential([newer, older], "org/repo", NOW)
        assert chosen is not None and chosen.id == "a"