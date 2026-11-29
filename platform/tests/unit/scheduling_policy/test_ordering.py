"""E7a: band-weighted admission ordering (tenant DRF x BU weight -> band -> EDF)."""

from __future__ import annotations

from datetime import timedelta

from services.scheduler.admission import choose_batch, group_candidates
from tests.conftest import FIXED_NOW, make_entry
from tidal.fairshare import band_edf_sort, drf_allocate
from tidal.models import ResourceUsage


def test_edf_sort__band_weight_precedes_deadline() -> None:
    entries = [
        make_entry(task_id="bulk", deadline=FIXED_NOW + timedelta(hours=1)),
        make_entry(task_id="p0", deadline=FIXED_NOW + timedelta(hours=5)),
    ]
    ordered = band_edf_sort(entries, {"bulk": 10.0, "p0": 100.0})
    assert [entry.task_id for entry in ordered] == ["p0", "bulk"]


def test_edf_sort__within_band_edf_then_priority() -> None:
    earlier = make_entry(task_id="earlier", deadline=FIXED_NOW + timedelta(hours=1))
    later = make_entry(task_id="later", deadline=FIXED_NOW + timedelta(hours=2))
    ordered = band_edf_sort([later, earlier], {"earlier": 5.0, "later": 5.0})
    assert [entry.task_id for entry in ordered] == ["earlier", "later"]


def test_group_candidates__band_weights_preserved() -> None:
    low = make_entry(task_id="low", deadline=FIXED_NOW + timedelta(hours=1))
    high = make_entry(task_id="high", deadline=FIXED_NOW + timedelta(hours=9))
    grouped = group_candidates(
        [low, high], per_tenant_cap=10, band_weights={"low": 1.0, "high": 90.0}
    )
    assert [entry.task_id for entry in grouped["tenant-1"]] == ["high", "low"]


def test_choose_batch__band_ordering_beats_tenant_share() -> None:
    high = make_entry(task_id="high", tenant_id="a", priority=90)
    low = make_entry(task_id="low", tenant_id="b", priority=10)
    chosen = choose_batch(
        group_candidates([low, high], band_weights={"high": 100.0, "low": 1.0}),
        {},
        {"a": 1.0, "b": 1.0},
        capacity_slots=2,
        band_weights={"high": 100.0, "low": 1.0},
    )
    assert chosen[0] == "high"


def test_drf_allocate__bu_weight_changes_tenant_order() -> None:
    gpu = make_entry(task_id="gpu", tenant_id="gpu")
    ops = make_entry(task_id="ops", tenant_id="ops")
    usage = {
        "gpu": ResourceUsage(cpu=0.4),
        "ops": ResourceUsage(cpu=0.35),
    }
    # Effective weights: gpu tenant weight 1 x bu_weight 2 = 2; ops 1.
    picked = drf_allocate(
        {"gpu": [gpu], "ops": [ops]},
        usage,
        {"gpu": 2.0, "ops": 1.0},
        1,
    )
    assert picked == ["gpu"]


def test_drf_allocate__max_picks_caps_per_tenant_per_cycle() -> None:
    entries = {
        "a": [make_entry(task_id=f"a{i}", tenant_id="a") for i in range(4)],
        "b": [make_entry(task_id="b0", tenant_id="b")],
    }
    picked = drf_allocate(
        entries,
        {},
        {"a": 1.0, "b": 1.0},
        10,
        max_picks={"a": 2, "b": 1},
    )
    assert picked.count("a0") + picked.count("a1") + picked.count("a2") + picked.count("a3") == 2
    assert "b0" in picked
    assert len(picked) == 3


def test_drf_allocate__max_picks_zero_skips_tenant() -> None:
    picked = drf_allocate(
        {
            "a": [make_entry(task_id="a0", tenant_id="a")],
            "b": [make_entry(task_id="b0", tenant_id="b")],
        },
        {},
        {"a": 1.0, "b": 1.0},
        5,
        max_picks={"a": 0},
    )
    assert picked == ["b0"]