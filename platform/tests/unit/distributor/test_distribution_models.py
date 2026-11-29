"""T1: distribution/settlement models, state machines and param parsing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.distribution import (
    DISTRIBUTION_TRANSITIONS,
    MAX_DISTRIBUTION_ATTEMPTS,
    SETTLEMENT_TRANSITIONS,
    Credential,
    CredentialPurpose,
    DistributionRecord,
    DistributionState,
    DistributionTarget,
    NotificationPreference,
    SettlementRecord,
    context_refs_from_params,
    distribution_targets_from_params,
    validate_distribution_transition,
    validate_settlement_transition,
)
from tidal.errors import InvalidTransition, ValidationError

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def target(**overrides) -> DistributionTarget:
    data = {
        "kind": "git_push",
        "host": "git.example.com",
        "repo": "org/repo",
        "branch": "feature/x",
    }
    data.update(overrides)
    return DistributionTarget(**data)


def record(**overrides) -> DistributionRecord:
    data = {
        "id": "d" * 32,
        "task_id": "t" * 32,
        "owner_uid": "u-1",
        "target": target(),
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return DistributionRecord(**data)


def settlement(**overrides) -> SettlementRecord:
    data = {
        "id": "s" * 32,
        "tenant_id": "tenant-1",
        "period": "2026-11",
        "cpu_hours": 12.5,
        "tokens": 1000,
        "task_count": 3,
        "amount": Decimal("18.50"),
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return SettlementRecord(**data)


def test_contract_state_tables():
    assert DISTRIBUTION_TRANSITIONS["pending"] == frozenset({"distributing"})
    assert DISTRIBUTION_TRANSITIONS["distributing"] == frozenset(
        {"delivered", "failed", "conflict_mr"}
    )
    assert DISTRIBUTION_TRANSITIONS["failed"] == frozenset({"distributing"})
    assert DISTRIBUTION_TRANSITIONS["delivered"] == frozenset()
    assert DISTRIBUTION_TRANSITIONS["conflict_mr"] == frozenset()
    assert SETTLEMENT_TRANSITIONS["pending"] == frozenset({"confirmed", "disputed"})
    assert SETTLEMENT_TRANSITIONS["confirmed"] == frozenset({"settled", "disputed"})
    assert SETTLEMENT_TRANSITIONS["disputed"] == frozenset({"confirmed"})
    assert SETTLEMENT_TRANSITIONS["settled"] == frozenset()
    assert MAX_DISTRIBUTION_ATTEMPTS == 3


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "distributing"),
        ("distributing", "delivered"),
        ("distributing", "failed"),
        ("distributing", "conflict_mr"),
        ("failed", "distributing"),
    ],
)
def test_valid_distribution_transitions(current, target):
    validate_distribution_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "delivered"),
        ("delivered", "distributing"),
        ("conflict_mr", "delivered"),
        ("failed", "delivered"),
        (DistributionState.DELIVERED, DistributionState.FAILED),
    ],
)
def test_invalid_distribution_transitions(current, target):
    with pytest.raises(InvalidTransition):
        validate_distribution_transition(current, target)


def test_record_transition_increments_attempts_and_timestamps():
    first = record()
    started = first.transition(DistributionState.DISTRIBUTING, NOW + timedelta(seconds=1))
    assert started.state == "distributing"
    assert started.attempts == 1
    assert started.updated_at == NOW + timedelta(seconds=1)
    delivered = started.transition(
        "delivered", NOW + timedelta(seconds=2), result_ref="abc123"
    )
    assert delivered.state == "delivered"
    assert delivered.result_ref == "abc123"
    assert delivered.attempts == 1


def test_record_retry_increments_and_stops_at_budget():
    failed = record(state="failed", attempts=MAX_DISTRIBUTION_ATTEMPTS, error="boom")
    with pytest.raises(InvalidTransition):
        failed.transition("distributing", NOW + timedelta(seconds=1))
    retry = record(state="failed", attempts=1, error="boom")
    started = retry.transition("distributing", NOW + timedelta(seconds=1))
    assert started.attempts == 2


@pytest.mark.parametrize(
    ("state", "kwargs"),
    [
        ("delivered", {}),
        ("conflict_mr", {}),
        ("failed", {}),
        ("failed", {"error": ""}),
    ],
)
def test_record_requires_result_or_error_on_terminal_transitions(state, kwargs):
    source = record(state="distributing", attempts=1)
    with pytest.raises(ValidationError):
        source.transition(state, NOW + timedelta(seconds=1), **kwargs)


def test_record_rejects_backwards_clock():
    with pytest.raises(ValidationError):
        record().transition("distributing", NOW - timedelta(seconds=1))
    with pytest.raises(ValidationError):
        record().transition("distributing", datetime(2026, 1, 1))


def test_models_are_frozen():
    rec = record()
    with pytest.raises(PydanticValidationError):
        rec.state = "delivered"  # type: ignore[misc]
    credential = Credential(
        id="c" * 32,
        owner_uid="u-1",
        purpose=CredentialPurpose.GIT_PUSH,
        host="git.example.com",
        scope={"repo": "org/repo", "branch": "main"},
        created_at=NOW,
    )
    with pytest.raises(PydanticValidationError):
        credential.status = "revoked"  # type: ignore[misc]


@pytest.mark.parametrize(
    "data",
    [
        {"kind": "git_push", "host": "git.example.com", "repo": "org/repo"},
        {"kind": "git_push", "host": "git.example.com", "repo": "org/repo", "branch": "a b"},
        {"kind": "git_push", "host": "git.example.com", "repo": "org/../repo", "branch": "x"},
        {"kind": "git_push", "host": "https://git.example.com", "repo": "org/repo", "branch": "x"},
        {"kind": "file_sync"},
        {"kind": "file_sync", "path_prefix": "../escape"},
        {"kind": "file_sync", "path_prefix": "/abs"},
        {"kind": "file_sync", "path_prefix": "a/../../b"},
        {"kind": "webhook"},
        {"kind": "webhook", "webhook_url": "ftp://example.com/hook"},
        {"kind": "webhook", "webhook_url": "https://user:pass@example.com/hook"},
        {"kind": "console", "host": "git.example.com", "repo": None},
    ],
)
def test_target_shape_validation_rejects_bad_targets(data):
    if data["kind"] == "console":
        # console is valid; this case documents that no extra fields are needed.
        assert DistributionTarget(**data).kind == "console"
        return
    with pytest.raises(PydanticValidationError):
        DistributionTarget(**data)


def test_target_accepts_all_contract_kinds():
    assert target().kind == "git_push"
    assert DistributionTarget(kind="file_sync", path_prefix="reports/2026").kind == "file_sync"
    assert (
        DistributionTarget(kind="webhook", webhook_url="https://hooks.example.com/x").kind
        == "webhook"
    )
    assert DistributionTarget(kind="console").kind == "console"


def test_target_normalizes_host_and_checks_webhook_host_consistency():
    assert target(host="GIT.Example.com.").host == "git.example.com"
    assert (
        DistributionTarget(
            kind="webhook", host="hooks.example.com", webhook_url="https://hooks.example.com/x"
        ).host
        == "hooks.example.com"
    )
    with pytest.raises(PydanticValidationError):
        DistributionTarget(
            kind="webhook", host="other.example.com", webhook_url="https://hooks.example.com/x"
        )


def test_distribution_targets_from_params():
    assert distribution_targets_from_params({}) == []
    parsed = distribution_targets_from_params(
        {"distribution": [{"kind": "console"}, {"kind": "file_sync", "path_prefix": "a/b"}]}
    )
    assert [item.kind for item in parsed] == ["console", "file_sync"]
    assert parsed[1].path_prefix == "a/b"
    assert distribution_targets_from_params({"distribution": [target()]})[0].kind == "git_push"
    for params in (
        {"distribution": "nope"},
        {"distribution": [{"kind": "nope"}]},
        {"distribution": [{"kind": "file_sync", "path_prefix": "../x"}]},
    ):
        with pytest.raises(ValidationError):
            distribution_targets_from_params(params)


def test_context_refs_from_params():
    assert context_refs_from_params({}) == ()
    assert context_refs_from_params({"context_refs": ["mcp://kb/1", "s3://b/k"]}) == (
        "mcp://kb/1",
        "s3://b/k",
    )
    for params in (
        {"context_refs": "nope"},
        {"context_refs": [1]},
        {"context_refs": [""]},
    ):
        with pytest.raises(ValidationError):
            context_refs_from_params(params)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "confirmed"),
        ("confirmed", "settled"),
        ("pending", "disputed"),
        ("confirmed", "disputed"),
        ("disputed", "confirmed"),
    ],
)
def test_valid_settlement_transitions(current, target):
    validate_settlement_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "settled"),
        ("settled", "disputed"),
        ("disputed", "settled"),
        ("disputed", "pending"),
    ],
)
def test_invalid_settlement_transitions(current, target):
    with pytest.raises(InvalidTransition):
        validate_settlement_transition(current, target)


def test_settlement_transition_flow():
    pending = settlement()
    confirmed = pending.transition("confirmed", NOW + timedelta(seconds=1), actor="admin-1")
    assert confirmed.state == "confirmed"
    assert confirmed.confirmed_by == "admin-1"
    settled = confirmed.transition("settled", NOW + timedelta(seconds=2), actor="admin-1")
    assert settled.state == "settled"
    assert settled.settled_at == NOW + timedelta(seconds=2)
    disputed = pending.transition("disputed", NOW + timedelta(seconds=1), actor="admin-2")
    rechecked = disputed.transition("confirmed", NOW + timedelta(seconds=2), actor="admin-3")
    assert rechecked.confirmed_by == "admin-3"
    with pytest.raises(ValidationError):
        pending.transition("confirmed", NOW + timedelta(seconds=1), actor="")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("period", "2026-13"),
        ("period", "26-11"),
        ("cpu_hours", -1.0),
        ("tokens", -1),
        ("task_count", -1),
        ("amount", Decimal("-0.01")),
        ("currency", "EU"),
    ],
)
def test_settlement_field_validation(field, value):
    with pytest.raises(PydanticValidationError):
        settlement(**{field: value})


def test_notification_preference_routing_model():
    pref = NotificationPreference(
        uid="u-1", channels=["inapp", "email"], events=["task.*"], email="u@example.com"
    )
    assert pref.wants("task.succeeded")
    assert not pref.wants("distribution.delivered")
    everything = NotificationPreference(uid="u-1")
    assert everything.channels == ["inapp"]
    assert everything.wants("anything")
    im = NotificationPreference(
        uid="u-1", channels=["im"], im_webhook="https://hooks.example.com/im"
    )
    assert im.channels == ["im"]
    with pytest.raises(PydanticValidationError):
        NotificationPreference(uid="u-1", channels=["im"])
    with pytest.raises(PydanticValidationError):
        NotificationPreference(uid="u-1", channels=["email"])
    with pytest.raises(PydanticValidationError):
        NotificationPreference(uid="u-1", channels=["inapp", "inapp"])
    with pytest.raises(PydanticValidationError):
        NotificationPreference(uid="u-1", channels=["pager"])