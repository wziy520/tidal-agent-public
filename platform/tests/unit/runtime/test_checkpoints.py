"""T10-04/T10-05: atomic two-step checkpoints and tolerant recovery."""

from __future__ import annotations

import json

import pytest
from tidal_runtime.clients.checkpoints import (
    LATEST_KEY,
    CheckpointManager,
)
from tidal_runtime.clients.objects import InMemoryObjectStore
from tidal_runtime.errors import CheckpointCorrupt, CheckpointIncompatible

from tests.unit.runtime.conftest import NOW, make_ctx, make_spec, make_store
from tidal.models import TaskType

BLOB = {
    "handler": "code_dev",
    "handler_version": "1.0.0",
    "input_hash": "abc",
    "completed_ids": ["a"],
}


def _manager(store: InMemoryObjectStore) -> CheckpointManager:
    return CheckpointManager(store, "task-1", clock=lambda: NOW)


async def test_write_step_then_latest() -> None:
    store = InMemoryObjectStore(root_uri="s3://bucket/10086/task-1/")
    manager = _manager(store)
    uri = await manager.save(3, BLOB)
    assert store.writes == ["checkpoints/step-0003.json", LATEST_KEY]
    assert uri.endswith("checkpoints/step-0003.json")
    pointer = json.loads(store.objects[LATEST_KEY])
    assert pointer["step"] == 3
    assert pointer["sha256"] == __import__("hashlib").sha256(
        store.objects["checkpoints/step-0003.json"]
    ).hexdigest()


async def test_canonical_json_stable() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(1, {"b": 2, "a": 1, "f": 1.5})
    first = store.objects["checkpoints/step-0001.json"]
    store.objects.clear()
    await manager.save(1, {"f": 1.5, "a": 1, "b": 2})
    assert store.objects["checkpoints/step-0001.json"] == first
    assert b"1.500000" in first


async def test_load_latest_roundtrip() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(3, BLOB)
    checkpoint = await manager.load_latest(
        expected_input_hash="abc",
        expected_handler="code_dev",
        expected_handler_version="1.0.0",
    )
    assert checkpoint is not None
    assert checkpoint.step == 3
    assert checkpoint.data["completed_ids"] == ["a"]
    assert checkpoint.input_hash == "abc"


async def test_missing_store_returns_none() -> None:
    manager = _manager(InMemoryObjectStore())
    assert await manager.load_latest() is None


async def test_input_hash_mismatch_fatal() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(3, BLOB)
    with pytest.raises(CheckpointIncompatible):
        await manager.load_latest(expected_input_hash="different")


async def test_handler_version_mismatch_fatal() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(3, BLOB)
    with pytest.raises(CheckpointIncompatible):
        await manager.load_latest(expected_handler_version="9.9.9")


async def test_latest_missing_falls_back_to_max_step() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(1, BLOB)
    await manager.save(3, {**BLOB, "step_marker": 3})
    del store.objects[LATEST_KEY]
    checkpoint = await manager.load_latest(expected_input_hash="abc")
    assert checkpoint is not None
    assert checkpoint.step == 3
    assert checkpoint.data["step_marker"] == 3


async def test_corrupt_sha_falls_back() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    await manager.save(1, {**BLOB, "marker": "one"})
    await manager.save(2, {**BLOB, "marker": "two"})
    pointer = json.loads(store.objects[LATEST_KEY])
    pointer["sha256"] = "0" * 64
    store.objects[LATEST_KEY] = json.dumps(pointer).encode()
    checkpoint = await manager.load_latest()
    assert checkpoint is not None
    assert checkpoint.step == 1
    assert checkpoint.data["marker"] == "one"


async def test_corrupt_beyond_limit_fatal() -> None:
    store = InMemoryObjectStore()
    manager = _manager(store)
    for step in (1, 2, 3):
        await manager.save(step, {**BLOB, "marker": step})
    pointer = json.loads(store.objects[LATEST_KEY])
    pointer["sha256"] = "0" * 64
    store.objects[LATEST_KEY] = json.dumps(pointer).encode()
    for step in (1, 2, 3):
        store.objects[f"checkpoints/step-{step:04d}.json"] = b"{corrupt"
    with pytest.raises(CheckpointCorrupt):
        await manager.load_latest()


async def test_resume_skips_completed_ids() -> None:
    spec = make_spec(
        TaskType.CODE_DEV,
        {
            "mode": "unit_test_backfill",
            "repo": {"url": "s3://x/repo.git"},
            "targets": ["src/a.py", "src/b.py"],
            "rules": [],
        },
    )
    ctx = make_ctx(spec, store=make_store(spec))
    await ctx.checkpoint(
        2, {"completed_ids": ["materialize", "src/a.py"], "patch_parts": []}
    )
    checkpoint = await ctx.resume()
    assert checkpoint is not None
    assert "src/a.py" in checkpoint.data["completed_ids"]
    assert ctx.usage.tokens == 0