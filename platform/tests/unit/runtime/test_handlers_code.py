"""T11-05: code_dev and code_eval handlers."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError as PydanticValidationError
from tidal_runtime.errors import DrainRequested
from tidal_runtime.handlers.code_dev.handler import CodeDevHandler
from tidal_runtime.handlers.code_dev.params import CodeDevParams
from tidal_runtime.handlers.code_eval.handler import CodeEvalHandler
from tidal_runtime.handlers.common import is_valid_unified_diff

from tests.unit.runtime.conftest import FakeLLM, make_spec, make_store
from tidal.models import TaskType


def _dev_spec(targets=("src/a.py",), mode="unit_test_backfill", rules=None):
    return make_spec(
        TaskType.CODE_DEV,
        {
            "mode": mode,
            "repo": {"url": "s3://tidal-artifacts/10086/repo.git"},
            "targets": list(targets),
            "rules": list(rules or []),
        },
    )


def test_code_dev_path_traversal_rejected() -> None:
    for target in ("../etc/passwd", "/etc/passwd", "src/../../x", ".."):
        with pytest.raises(PydanticValidationError):
            CodeDevParams(
                targets=[target],
                repo={"url": "s3://x"},
            )


def test_code_dev_command_allowlist() -> None:
    with pytest.raises(PydanticValidationError):
        CodeDevParams(
            targets=["a.py"], repo={"url": "s3://x"}, validate_command="rm -rf /"
        )
    CodeDevParams(
        targets=["a.py"],
        repo={"url": "s3://x"},
        validate_command="python -m compileall src",
    )


async def test_code_dev_checkpoint_per_target(ctx_factory) -> None:
    spec = _dev_spec(targets=("src/a.py", "src/b.py"))
    ctx = ctx_factory(spec, llm=FakeLLM(response="not a diff"))
    result = await CodeDevHandler().run(ctx, CodeDevHandler().validate_params(spec.params))
    assert result.status.value == "succeeded"
    keys = ctx.objects.writes
    assert "checkpoints/step-0002.json" in keys
    assert "checkpoints/step-0003.json" in keys
    latest = json.loads(ctx.objects.objects["checkpoints/latest.json"])
    assert latest["step"] == 3
    checkpoint = json.loads(
        ctx.objects.objects["checkpoints/step-0003.json"]
    )
    assert sorted(checkpoint["completed_ids"]) == ["materialize", "src/a.py", "src/b.py"]


async def test_code_dev_patch_valid(ctx_factory) -> None:
    spec = _dev_spec(targets=("src/a.py",))
    ctx = ctx_factory(spec, llm=FakeLLM(response="not a diff"))
    result = await CodeDevHandler().run(ctx, CodeDevHandler().validate_params(spec.params))
    patch = ctx.objects.objects["artifacts/fix.patch"].decode()
    assert is_valid_unified_diff(patch)
    assert result.summary["llm_fallback"] is True
    assert any(ref.name == "fix.patch" for ref in result.artifacts)


async def test_code_dev_codemod_is_deterministic(tmp_path, ctx_factory) -> None:
    spec = make_spec(
        TaskType.CODE_DEV,
        {
            "mode": "codemod",
            "repo": {"url": "s3://x"},
            "targets": ["src/a.py"],
            "rules": ["return 1=>return 2"],
        },
    )
    llm = FakeLLM(response="should not be used")
    ctx = ctx_factory(spec, llm=llm)
    (ctx.workspace / "src" / "a.py").write_text("def f():\n    return 1\n")
    result = await CodeDevHandler().run(ctx, CodeDevHandler().validate_params(spec.params))
    assert result.summary["llm_fallback"] is False
    assert llm.calls == []
    patch = ctx.objects.objects["artifacts/fix.patch"].decode()
    assert "+    return 2" in patch


async def test_code_dev_resume_skips_completed_targets(ctx_factory) -> None:
    spec = _dev_spec(targets=("src/a.py", "src/b.py"))
    store = make_store(spec)
    ctx = ctx_factory(spec, store=store, llm=FakeLLM(response="not a diff"))
    await ctx.checkpoint(
        2,
        {
            "completed_ids": ["materialize", "src/a.py"],
            "patch_parts": ["--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"],
            "llm_fallback": False,
        },
    )
    result = await CodeDevHandler().run(ctx, CodeDevHandler().validate_params(spec.params))
    assert result.status.value == "succeeded"
    assert len(ctx.llm.calls) == 1

    # Interrupted run kept the completed target's patch and added the new one.
    patch = store.objects["artifacts/fix.patch"].decode()
    assert "src/a.py" in patch
    assert "test_b.py" in patch


async def test_code_dev_drain_at_boundary(ctx_factory) -> None:
    spec = _dev_spec(targets=("src/a.py", "src/b.py"))
    ctx = ctx_factory(spec, llm=FakeLLM(response="not a diff"))

    original = ctx.checkpoint

    async def interrupting(step, blob):
        uri = await original(step, blob)
        if step == 2:
            raise DrainRequested(step)
        return uri

    ctx.checkpoint = interrupting
    with pytest.raises(DrainRequested):
        await CodeDevHandler().run(ctx, CodeDevHandler().validate_params(spec.params))


def _eval_spec(store, rows, *, shard_size=2, metrics=("accuracy",)):
    dataset = "\n".join(json.dumps(row) for row in rows)
    store.objects["inputs/dataset.jsonl"] = dataset.encode()
    return make_spec(
        TaskType.CODE_EVAL,
        {
            "suite": "model_eval",
            "dataset_uri": store.root_uri + "inputs/dataset.jsonl",
            "shard_size": shard_size,
            "metrics": list(metrics),
        },
    )


async def test_code_eval_shard_resume(ctx_factory) -> None:
    store = make_store()
    rows = [{"id": f"s{i}", "prompt": f"q{i}", "expected": 1} for i in range(4)]
    spec = _eval_spec(store, rows)
    ctx = ctx_factory(spec, store=store, llm=FakeLLM())
    seeded = [
        {"id": "s0", "sample_id": "s0", "prompt_version": None, "score": 1,
         "expected": 1, "latency_ms": 0, "flaky_verdict": "unknown"},
        {"id": "s1", "sample_id": "s1", "prompt_version": None, "score": 1,
         "expected": 1, "latency_ms": 0, "flaky_verdict": "unknown"},
    ]
    await ctx.checkpoint(
        2,
        {"results": seeded, "completed_samples": ["s0", "s1"], "cursor": 1},
    )
    result = await CodeEvalHandler().run(
        ctx, CodeEvalHandler().validate_params(spec.params)
    )
    assert len(ctx.llm.calls) == 2, "resumed samples must not call the model again"
    assert result.summary["total"] == 4
    assert result.tokens_used == 14, "resumed usage is not recounted"
    metrics = json.loads(store.objects["artifacts/metrics.json"])
    assert metrics["accuracy"] == pytest.approx(1.0)


async def test_code_eval_unknown_sample_excluded(ctx_factory) -> None:
    store = make_store()
    rows = [
        {"id": "s0", "prompt": "x", "expected": 1},
        {"id": "s1", "prompt": "y", "expected": 1, "known": False},
        {"id": "s2", "prompt": "z", "expected": 1},
    ]
    spec = _eval_spec(store, rows, shard_size=1)
    ctx = ctx_factory(spec, store=store, llm=FakeLLM())
    result = await CodeEvalHandler().run(
        ctx, CodeEvalHandler().validate_params(spec.params)
    )
    assert result.summary["skipped_unknown"] == 1
    assert result.summary["total"] == 2


async def test_code_eval_static_gate(ctx_factory) -> None:
    store = make_store()
    rows = [
        {"id": "ok", "text": "x = 1"},
        {"id": "bad", "text": "def broken(:"},
    ]
    spec = make_spec(
        TaskType.CODE_EVAL,
        {
            "suite": "static_gate",
            "dataset_uri": store.root_uri + "inputs/dataset.jsonl",
            "shard_size": 10,
        },
    )
    store.objects["inputs/dataset.jsonl"] = "\n".join(
        json.dumps(row) for row in rows
    ).encode()
    ctx = ctx_factory(spec, store=store)
    await CodeEvalHandler().run(
        ctx, CodeEvalHandler().validate_params(spec.params)
    )
    samples = store.objects["artifacts/samples.jsonl"].decode().splitlines()
    scores = {json.loads(line)["sample_id"]: json.loads(line)["score"] for line in samples}
    assert scores == {"ok": 1, "bad": 0}

async def test_code_dev_forwards_instruction_to_the_model(ctx_factory):
    """US-101/US-106: the submitted intent reaches the model prompt."""

    spec = make_spec(
        TaskType.CODE_DEV,
        {
            "mode": "unit_test_backfill",
            "repo": {"url": "s3://tidal-artifacts/10086/repo.git"},
            "targets": ["src/a.py"],
            "rules": [],
            "instruction": "补测边界条件，禁止修改生产代码",
        },
    )
    llm = FakeLLM(response="not a diff")
    ctx = ctx_factory(spec, llm=llm)
    result = await CodeDevHandler().run(
        ctx, CodeDevHandler().validate_params(spec.params)
    )
    assert result.status.value == "succeeded"
    assert any(
        "补测边界条件" in message["content"]
        for call in llm.calls
        for message in call["messages"]
    )
