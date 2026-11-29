from __future__ import annotations

from datetime import timedelta

import pytest

from tests.conftest import FIXED_NOW, make_entry
from tidal.fairshare import aging_boost, drf_allocate, edf_sort
from tidal.models import ResourceUsage


def test_edf_sort__deadline_ascending_none_last():
    entries = [
        make_entry(task_id="none", deadline=None),
        make_entry(task_id="late", deadline=FIXED_NOW + timedelta(hours=2)),
        make_entry(task_id="early", deadline=FIXED_NOW + timedelta(hours=1)),
    ]
    assert [e.task_id for e in edf_sort(entries)] == ["early", "late", "none"]


def test_edf_sort__same_deadline_priority_then_seq():
    deadline = FIXED_NOW + timedelta(hours=1)
    entries = [
        make_entry(task_id="c", deadline=deadline, priority=10, enqueue_seq=3),
        make_entry(task_id="a", deadline=deadline, priority=80, enqueue_seq=2),
        make_entry(task_id="b", deadline=deadline, priority=80, enqueue_seq=1),
    ]
    assert [e.task_id for e in edf_sort(entries)] == ["b", "a", "c"]


def test_edf_sort__none_deadline_priority_and_seq():
    entries = [
        make_entry(task_id="b", deadline=None, priority=50, enqueue_seq=2),
        make_entry(task_id="a", deadline=None, priority=50, enqueue_seq=1),
    ]
    assert [e.task_id for e in edf_sort(entries)] == ["a", "b"]


def test_edf_sort__does_not_mutate_input():
    entries = [
        make_entry(task_id="b", deadline=None, enqueue_seq=2),
        make_entry(task_id="a", deadline=None, enqueue_seq=1),
    ]
    snapshot = list(entries)
    edf_sort(entries)
    assert entries == snapshot


def test_edf_sort__empty__empty():
    assert edf_sort([]) == []


@pytest.mark.parametrize(
    ("wait_s", "expected"),
    [(0, 0.0), (900, 0.25), (1800, 0.5), (3600, 1.0), (7200, 1.0)],
)
def test_aging_boost__monotonic_clamped(wait_s, expected):
    entry = make_entry(queued_at=FIXED_NOW - timedelta(seconds=wait_s))
    assert aging_boost(entry, FIXED_NOW) == pytest.approx(expected)


def test_aging_boost__future_queued_at__zero():
    entry = make_entry(queued_at=FIXED_NOW + timedelta(seconds=60))
    assert aging_boost(entry, FIXED_NOW) == 0.0


def test_aging_boost__non_positive_reference__zero():
    entry = make_entry()
    assert aging_boost(entry, FIXED_NOW, t_ref_s=0) == 0.0


def test_drf_allocate__zero_capacity__empty():
    assert drf_allocate({"t": [make_entry()]}, {}, {}, 0) == []


def test_drf_allocate__empty_candidates__empty():
    assert drf_allocate({}, {}, {}, 10) == []


def test_drf_allocate__equal_weight__lower_share_first():
    low = make_entry(task_id="low", tenant_id="a")
    high = make_entry(task_id="high", tenant_id="b")
    picked = drf_allocate(
        {"a": [low], "b": [high]},
        {"a": ResourceUsage(cpu=0.2), "b": ResourceUsage(cpu=0.4)},
        {"a": 1.0, "b": 1.0},
        1,
    )
    assert picked == ["low"]


def test_drf_allocate__higher_weight__wins_when_shares_close():
    weighted = make_entry(task_id="weighted", tenant_id="a")
    plain = make_entry(task_id="plain", tenant_id="b")
    picked = drf_allocate(
        {"a": [weighted], "b": [plain]},
        {"a": ResourceUsage(cpu=0.4), "b": ResourceUsage(cpu=0.39)},
        {"a": 2.0, "b": 1.0},
        1,
    )
    assert picked == ["weighted"]


def test_drf_allocate__edf_breaks_rounding_tie():
    far = make_entry(
        task_id="far", tenant_id="a", deadline=FIXED_NOW + timedelta(hours=5)
    )
    near = make_entry(
        task_id="near", tenant_id="b", deadline=FIXED_NOW + timedelta(hours=1)
    )
    picked = drf_allocate(
        {"a": [far], "b": [near]},
        {"a": ResourceUsage(cpu=0.2000), "b": ResourceUsage(cpu=0.2004)},
        {"a": 1.0, "b": 1.0},
        1,
    )
    assert picked == ["near"]


def test_drf_allocate__aging_prevents_starvation():
    old = make_entry(
        task_id="old",
        tenant_id="a",
        queued_at=FIXED_NOW - timedelta(hours=4),
    )
    fresh = make_entry(
        task_id="fresh", tenant_id="b", queued_at=FIXED_NOW
    )
    picked = drf_allocate(
        {"a": [old], "b": [fresh]},
        {"a": ResourceUsage(cpu=0.3, evaluated_at=FIXED_NOW),
         "b": ResourceUsage(cpu=0.25, evaluated_at=FIXED_NOW)},
        {"a": 1.0, "b": 1.0},
        1,
    )
    assert picked == ["old"]


def test_drf_allocate__same_tenant_not_drained_in_one_round():
    entries_a = [make_entry(task_id=f"a{i}", tenant_id="a") for i in range(3)]
    entries_b = [make_entry(task_id=f"b{i}", tenant_id="b") for i in range(3)]
    picked = drf_allocate(
        {"a": entries_a, "b": entries_b},
        {"a": ResourceUsage(cpu=0.0), "b": ResourceUsage(cpu=0.0)},
        {"a": 1.0, "b": 1.0},
        2,
    )
    assert len(picked) == 2
    assert {task_id[0] for task_id in picked} == {"a", "b"}


def test_drf_allocate__local_usage_increments_after_pick():
    entries = [
        make_entry(task_id="a0", tenant_id="a", est_cpu=10.0, est_mem_gb=10.0),
        make_entry(task_id="a1", tenant_id="a", est_cpu=10.0, est_mem_gb=10.0),
        make_entry(task_id="b0", tenant_id="b"),
    ]
    picked = drf_allocate(
        {"a": entries[:2], "b": [entries[2]]},
        {"a": ResourceUsage(cpu=0.0, mem=0.0, cpu_capacity=10.0, mem_capacity=10.0),
         "b": ResourceUsage(cpu=0.0, mem=0.0)},
        {"a": 1.0, "b": 1.0},
        2,
    )
    # After ``a`` consumes its full capacity, ``b`` must be picked next.
    assert picked[0] == "a0"
    assert picked[1] == "b0"


def test_drf_allocate__result_never_exceeds_capacity_or_entries():
    candidates = {
        "a": [make_entry(task_id=f"a{i}", tenant_id="a") for i in range(2)],
        "b": [make_entry(task_id=f"b{i}", tenant_id="b") for i in range(2)],
    }
    assert len(drf_allocate(candidates, {}, {}, 3)) == 3
    assert len(drf_allocate(candidates, {}, {}, 100)) == 4


def test_drf_allocate__missing_usage_and_weights__defaults():
    picked = drf_allocate(
        {"a": [make_entry(task_id="x", tenant_id="a")]}, {}, {}, 1
    )
    assert picked == ["x"]


def test_drf_allocate__does_not_mutate_candidate_lists():
    entries = [make_entry(task_id="x"), make_entry(task_id="y")]
    candidates = {"a": entries}
    snapshot = list(entries)
    drf_allocate(candidates, {}, {}, 2)
    assert candidates["a"] == snapshot