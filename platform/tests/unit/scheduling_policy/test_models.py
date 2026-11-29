"""E7a: configurable priority bands and volume-control domain models."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.errors import ValidationError
from tidal.org import DataLevel
from tidal.scheduling_policy import (
    DEFAULT_PRIORITY_BANDS,
    PriorityBand,
    SchedulingPolicy,
    SchedulingPolicyDraft,
    TenantVolume,
    VolumeControl,
    compute_slots,
    default_policy,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def test_default_policy__three_bands_and_metadata() -> None:
    policy = default_policy(now=NOW, updated_by="admin")
    assert policy.id == "default"
    assert [band.name for band in policy.priority_bands] == ["P0", "P1", "P2"]
    assert [band.weight for band in policy.priority_bands] == [100.0, 50.0, 10.0]
    assert policy.version == 1
    assert policy.updated_by == "admin"
    assert policy.updated_at == NOW
    assert policy.mode == "enforce"
    assert policy.volume.global_concurrency_cap == 10000


def test_priority_band__frozen_and_match_keys_validated() -> None:
    band = PriorityBand(name="P0", weight=100.0, match={"priority_min": 90})
    with pytest.raises(PydanticValidationError):
        band.name = "P9"  # type: ignore[misc]
    with pytest.raises(PydanticValidationError):
        PriorityBand(name="bad", weight=1.0, match={"unknown": 1})
    with pytest.raises(PydanticValidationError):
        PriorityBand(name="bad", weight=0.0, match={})
    with pytest.raises(PydanticValidationError):
        PriorityBand(name="bad", weight=1.0, match={"clearance": "L9"})


def test_permissive_policy__duplicate_band_names_rejected() -> None:
    with pytest.raises(PydanticValidationError):
        SchedulingPolicy(
            priority_bands=(
                PriorityBand(name="P0", weight=10.0, match={}),
                PriorityBand(name="P0", weight=5.0, match={}),
            )
        )


def test_band_matching__task_type_bu_priority_and_clearance() -> None:
    policy = SchedulingPolicy(
        priority_bands=(
            PriorityBand(
                name="security",
                weight=90.0,
                match={"task_type": "review", "bu": "security"},
            ),
            PriorityBand(
                name="confirmed",
                weight=70.0,
                match={"clearance": "L3"},
            ),
            PriorityBand(
                name="high",
                weight=50.0,
                match={"priority_min": 80},
            ),
            PriorityBand(name="bulk", weight=5.0, match={}),
        ),
        task_type_defaults={},
    )
    assert (
        policy.band_for(
            task_type="review", bu="security", priority=10, clearance=DataLevel.L1
        ).name
        == "security"
    )
    assert (
        policy.band_for(
            task_type="doc", bu="ops", priority=10, clearance=DataLevel.L3
        ).name
        == "confirmed"
    )
    assert (
        policy.band_for(
            task_type="doc", bu="ops", priority=90, clearance=DataLevel.L1
        ).name
        == "high"
    )
    assert (
        policy.band_for(
            task_type="doc", bu="ops", priority=10, clearance=DataLevel.L1
        ).name
        == "bulk"
    )


def test_band_matching__task_type_defaults_select_default_band() -> None:
    policy = default_policy(now=NOW)
    # code_dev defaults to band index 1 (P1) at the model-default priority.
    assert (
        policy.band_for(
            task_type="code_dev", bu="bu-a", priority=50, clearance=DataLevel.L2
        ).name
        == "P1"
    )
    # Explicit priorities are never overridden.
    assert (
        policy.band_for(
            task_type="code_dev", bu="bu-a", priority=95, clearance=DataLevel.L2
        ).name
        == "P0"
    )
    assert (
        policy.band_for(
            task_type="doc", bu="bu-a", priority=40, clearance=DataLevel.L2
        ).name
        == "P2"
    )


def test_band_matching__no_match_falls_back_to_neutral_band() -> None:
    policy = SchedulingPolicy(
        priority_bands=(PriorityBand(name="only-high", weight=9.0, match={"priority_min": 99}),),
        task_type_defaults={},
    )
    band = policy.band_for(task_type="doc", bu="b", priority=10, clearance=DataLevel.L1)
    assert band.name == "default"
    assert band.weight == 1.0
    assert band.preempt_lower is False


def test_tenant_weight__bu_weight_multiplies_tenant_weight() -> None:
    policy = default_policy(now=NOW).model_copy(
        update={"bu_weights": {"gpu": 2.0, "ops": 0.5}}
    )
    assert policy.tenant_weight(3.0, "gpu") == 6.0
    assert policy.tenant_weight(3.0, "ops") == 1.5
    assert policy.tenant_weight(3.0, None) == 3.0
    assert policy.tenant_weight(3.0, "unknown") == 3.0


def test_volume_control__per_tenant_caps_and_pause_helpers() -> None:
    volume = VolumeControl(
        global_concurrency_cap=20,
        admission_rate_per_cycle=5,
        per_tenant_overrides={"t1": TenantVolume(max_concurrent=2, rate_per_cycle=1)},
        paused_tenants=("t2",),
    )
    assert volume.tenant_concurrency_cap("t1", default=20) == 2
    assert volume.tenant_concurrency_cap("t3", default=20) == 20
    assert volume.tenant_rate("t1") == 1
    assert volume.tenant_rate("t3") == 5
    assert volume.is_paused("t2") is True
    assert volume.is_paused("t1") is False
    paused = volume.pause(tenant_id="t3")
    assert paused.is_paused("t3") is True
    assert volume.is_paused("t3") is False  # immutable
    resumed = paused.resume(tenant_id="t3")
    assert resumed.is_paused("t3") is False
    global_paused = volume.pause()
    assert global_paused.global_paused is True
    assert global_paused.resume().global_paused is False


def test_compute_slots__min_of_headroom_global_rate_and_batch() -> None:
    volume = VolumeControl(
        global_concurrency_cap=100,
        admission_rate_per_cycle=30,
        batch_max=20,
        density_cap_per_node=8,
    )
    decision = compute_slots(volume, headroom_slots=75, active=10)
    assert decision.slots == 20
    assert decision.limiting == "batch_max"
    assert decision.headroom_slots == 75
    assert decision.global_remaining == 90

    rate_bound = compute_slots(volume, headroom_slots=75, active=85)
    assert rate_bound.slots == 15
    assert rate_bound.limiting == "global_cap"

    rate_volume = volume.model_copy(update={"batch_max": 500})
    rate_only = compute_slots(rate_volume, headroom_slots=75, active=60)
    assert rate_only.slots == 30
    assert rate_only.limiting == "admission_rate"

    headroom_only = compute_slots(volume, headroom_slots=5, active=0)
    assert headroom_only.slots == 5
    assert headroom_only.limiting == "headroom"

    paused = compute_slots(volume.pause(), headroom_slots=75, active=0)
    assert paused.slots == 0
    assert paused.limiting == "paused"


def test_compute_slots__never_negative() -> None:
    volume = VolumeControl(global_concurrency_cap=10)
    decision = compute_slots(volume, headroom_slots=-5, active=99)
    assert decision.slots == 0


def test_policy_update__version_increments_and_is_immutable() -> None:
    policy = default_policy(now=NOW, updated_by="admin")
    draft = SchedulingPolicyDraft(
        priority_bands=(
            PriorityBand(name="P0", weight=200.0, match={"priority_min": 90}),
            PriorityBand(name="P2", weight=10.0, match={}),
        ),
        task_type_defaults={"code_dev": 0},
        volume=policy.volume.model_copy(update={"admission_rate_per_cycle": 7}),
    )
    updated = policy.apply_draft(draft, actor="admin2", now=NOW + timedelta(minutes=1))
    assert updated.version == policy.version + 1
    assert updated.updated_by == "admin2"
    assert updated.updated_at == NOW + timedelta(minutes=1)
    assert updated.priority_bands[0].weight == 200.0
    assert updated.volume.admission_rate_per_cycle == 7
    # Original unchanged.
    assert policy.priority_bands == DEFAULT_PRIORITY_BANDS
    assert policy.volume.admission_rate_per_cycle == 500


def test_policy_update__clock_cannot_move_backwards() -> None:
    policy = default_policy(now=NOW)
    with pytest.raises(ValidationError):
        policy.apply_draft(SchedulingPolicyDraft(), actor="a", now=NOW - timedelta(seconds=1))


def test_policy__mode_grayscale() -> None:
    assert default_policy(now=NOW).mode == "enforce"
    shadow = SchedulingPolicy(mode="shadow")
    assert shadow.is_enforced is False
    with pytest.raises(PydanticValidationError):
        SchedulingPolicy(mode="off")