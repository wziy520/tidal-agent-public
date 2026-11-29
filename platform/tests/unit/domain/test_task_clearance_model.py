"""Frozen Task invariants for clearance, reviewer separation and batch lineage."""

from __future__ import annotations

import pytest

from tests.conftest import FIXED_NOW, make_task
from tidal.org import DataLevel


def test_data_level_cannot_undercut_the_clearance_floor():
    with pytest.raises(ValueError, match="below clearance"):
        make_task(clearance="L3", data_level=DataLevel.L2)


def test_high_clearance_reviewer_cannot_be_the_owner():
    with pytest.raises(ValueError, match="independent reviewer"):
        make_task(
            owner_uid="u-1",
            clearance="L3",
            data_level=DataLevel.L3,
            reviewer_uid="u-1",
        )


def test_high_clearance_task_accepts_independent_reviewer():
    task = make_task(
        owner_uid="u-1",
        clearance="L3",
        data_level=DataLevel.L3,
        reviewer_uid="rev-1",
    )
    assert task.clearance == "L3"
    assert task.reviewer_uid == "rev-1"


def test_batch_index_must_be_within_batch_size():
    with pytest.raises(ValueError, match="batch_index"):
        make_task(batch_id="b-1", batch_index=2, batch_size=2)
    task = make_task(batch_id="b-1", batch_index=1, batch_size=2)
    assert (task.batch_index, task.batch_size) == (1, 2)


def test_created_at_is_preserved_by_clearance_fields():
    task = make_task(clearance="L2", data_level=DataLevel.L2)
    assert task.created_at == FIXED_NOW