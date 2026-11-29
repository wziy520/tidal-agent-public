"""Compatibility and edge-path tests for the shared engine (spec 13 §3-§7)."""

from __future__ import annotations

import json
import sys
import types
from datetime import UTC, datetime
from enum import Enum
from types import SimpleNamespace
from typing import Any

import pytest

from services.runner.workflow_engine import (
    WorkflowContext,
    WorkflowDrained,
    WorkflowEngine,
    WorkflowFailed,
    WorkflowRunner,
    _coerce_step_result,
    _params_hash,
    resolve_step_inputs,
)
from tests.unit.workflow.conftest import (
    FakeDistributor,
    MemoryCheckpointStore,
    RecordingHandler,
    make_step,
    make_task,
    make_workflow,
)
from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError
from tidal.workflow import (
    ContextRef,
    StepDef,
    StepResult,
    StepStatus,
    StepType,
    WorkflowDef,
    WorkflowRun,
    validate_workflow_params,
)


class FakeTaskContext:
    """Duck-typed agent-runtime TaskContext."""

    def __init__(self, drained: bool = False) -> None:
        self.task = SimpleNamespace(
            id="task-x",
            tenant_id="tenant-1",
            owner_uid="u-1",
            params={"a": 1},
        )
        self.llm = object()
        self.mcp = object()
        self.artifacts = object()
        self.checkpoints = object()
        self.objects = object()
        self._drained = drained
        self.saved: list[tuple[int, dict[str, Any]]] = []
        self.usage: list[tuple[int, float]] = []

    def should_drain(self) -> bool:
        return self._drained

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        self.saved.append((step, blob))
        return f"memory://cp/{step}"

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage.append((tokens, cpu_seconds))


async def test_context_from_task_context_delegates_runtime_services() -> None:
    raw = FakeTaskContext()
    ctx = WorkflowContext.from_task_context(
        raw, resolved_context={"owner_uid": "u-9"}
    )
    assert ctx.task is raw.task
    assert ctx.params == {"a": 1}
    assert ctx.resolved_context["owner_uid"] == "u-9"
    assert ctx.llm is raw.llm and ctx.mcp is raw.mcp
    assert ctx.should_drain() is False
    assert await ctx.checkpoint(3, {"x": 1}) == "memory://cp/3"
    ctx.record_usage(7, 0.5)
    assert raw.saved == [(3, {"x": 1})]
    assert raw.usage == [(7, 0.5)]

    overridden = WorkflowContext.from_task_context(
        raw, params={"b": 2}, resolved_context={"z": 3}
    )
    assert overridden.params == {"b": 2}
    assert overridden.resolved_context == {"z": 3}

    raw._drained = True
    assert WorkflowContext.from_task_context(raw).should_drain() is True


async def test_context_checkpoint_without_writer_is_noop() -> None:
    ctx = WorkflowContext(task=make_task())
    assert await ctx.checkpoint(1, {}) == ""
    ctx.record_usage(1, 1.0)  # no recorder: must not raise


def test_context_resolve_inputs_handles_templates_and_step_refs() -> None:
    task = make_task(params={"p": 2, "branches": ["main"]})
    ctx = WorkflowContext(
        task=task,
        params={"p": 2, "branches": ["main"]},
        resolved_context={"context_refs": [{"uri": "mcp://g/x"}]},
        step_outputs={"s1": {"workdir": "/ws", "nested": {"deep": 1}}},
    )
    step = StepDef(
        id="s2",
        uses="llm_infer",
        inputs={
            "a": "${params.p}",
            "b": "${branches}",
            "c": "s1.workdir",
            "d": "s1.nested.deep",
            "missing": "s9.value",
            "literal": "${unknown}",
            "nested": {"x": "s1.workdir"},
            "items": ["s1.workdir"],
            "refs": "${context_refs}",
        },
    )
    resolved = ctx.resolve_inputs(step)
    assert resolved["a"] == 2
    assert resolved["b"] == ["main"]
    assert resolved["c"] == "/ws"
    assert resolved["d"] == 1
    assert resolved["missing"] == "s9.value"
    assert resolved["literal"] == "${unknown}"
    assert resolved["nested"] == {"x": "/ws"}
    assert resolved["items"] == ["/ws"]
    assert resolved["refs"] == [{"uri": "mcp://g/x"}]


def test_context_with_workflow_seeds_context_refs_once() -> None:
    task = make_task()
    workflow = make_workflow(
        context_refs=[ContextRef(uri="mcp://gitlab/list_repos")]
    )
    ctx = WorkflowContext(task=task)
    bound = ctx.with_workflow(workflow, {"s1": {"value": 1}})
    assert bound.params["context_refs"][0]["uri"] == "mcp://gitlab/list_repos"
    assert bound.resolved_context["context_refs"] == bound.params["context_refs"]
    assert bound.step_outputs["s1"]["value"] == 1
    seeded = WorkflowContext(task=task, params={"context_refs": ["mine"]})
    assert seeded.with_workflow(workflow, {}).params["context_refs"] == ["mine"]


def test_resolve_step_inputs_replaces_dependency_outputs_only() -> None:
    step = make_step(
        id="s2",
        uses="llm_infer",
        inputs={
            "a": "s1.workdir",
            "b": "${param}",
            "c": "s9.value",
            "d": "plain",
            "e": {"nested": "s1.workdir"},
            "f": ["s1.workdir"],
        },
    )
    resolved = resolve_step_inputs(step, {"s1": {"workdir": "/ws"}})
    assert resolved.inputs["a"] == "/ws"
    assert resolved.inputs["b"] == "${param}"
    assert resolved.inputs["c"] == "s9.value"
    assert resolved.inputs["d"] == "plain"
    assert resolved.inputs["e"] == {"nested": "/ws"}
    assert resolved.inputs["f"] == ["/ws"]


class PluginStepType(str, Enum):  # noqa: UP042 - deliberately mirrors a plugin
    DOMAIN = "domain"


def _register_plugin() -> None:
    module = types.ModuleType("workflow_plugin_fixture")
    module.StepType = PluginStepType
    sys.modules["workflow_plugin_fixture"] = module


def _third_party_handler(result: Any):
    class ThirdParty:
        name = "third_party"

        async def execute(self, step, ctx):
            assert step.type is PluginStepType.DOMAIN
            assert step.args == {"mode": "firmware"}
            return result

    ThirdParty.__module__ = "workflow_plugin_fixture"
    return ThirdParty()


def _domain_workflow(**step_overrides: Any) -> WorkflowDef:
    data = {
        "id": "US-777",
        "title": "plugin compat",
        "task_type": "code_eval",
        "steps": [
            StepDef(
                id="s1",
                type=StepType.DOMAIN,
                uses="third_party",
                outputs=["out.json"],
                args={"mode": "firmware"},
            )
        ],
    }
    data.update(step_overrides)
    return WorkflowDef(**data)


async def test_handler_adapter_speaks_third_party_enum_and_result() -> None:
    _register_plugin()
    result = SimpleNamespace(
        status="succeeded",
        outputs={"x": 1},
        artifacts=(
            SimpleNamespace(name="a.json", uri="s3://a"),
            "b.json",
            {"name": "c.json", "uri": "s3://c"},
        ),
        metrics={"score": 1},
        tokens_used=4,
        cpu_seconds=0.25,
    )
    engine = WorkflowEngine(
        {"third_party": _third_party_handler(result)}, MemoryCheckpointStore()
    )
    run = await engine.run(_domain_workflow(), make_task(), WorkflowContext(task=make_task()))
    assert run.is_complete
    assert run.artifacts == {
        "a.json": "s3://a",
        "b.json": "b.json",
        "c.json": "s3://c",
    }


async def test_third_party_skipped_status_marks_step_skipped() -> None:
    _register_plugin()
    engine = WorkflowEngine(
        {"third_party": _third_party_handler(SimpleNamespace(status="skipped"))},
        MemoryCheckpointStore(),
    )
    run = await engine.run(_domain_workflow(), make_task(), WorkflowContext(task=make_task()))
    assert run.step_states == {"s1": "skipped"}
    assert run.is_complete


async def test_third_party_failed_status_fails_workflow() -> None:
    _register_plugin()
    engine = WorkflowEngine(
        {
            "third_party": _third_party_handler(
                SimpleNamespace(status="failed", error="bad")
            )
        },
        MemoryCheckpointStore(),
    )
    with pytest.raises(WorkflowFailed) as caught:
        await engine.run(_domain_workflow(), make_task(), WorkflowContext(task=make_task()))
    assert caught.value.error == "bad"


def test_coerce_step_result_accepts_all_plugin_shapes() -> None:
    assert _coerce_step_result({"x": 1}).outputs == {"x": 1}
    assert _coerce_step_result(
        SimpleNamespace(status="failure", error="e")
    ).status is StepStatus.FATAL
    assert _coerce_step_result(
        SimpleNamespace(status="success")
    ).status is StepStatus.SUCCEEDED
    assert _coerce_step_result(
        SimpleNamespace(status="error")
    ).status is StepStatus.FATAL
    assert _coerce_step_result(
        SimpleNamespace(status="nonsense")
    ).status is StepStatus.FATAL
    retryable = _coerce_step_result(SimpleNamespace(status=StepStatus.RETRYABLE))
    assert retryable.status is StepStatus.RETRYABLE
    clamped = _coerce_step_result(
        SimpleNamespace(
            status="succeeded",
            tokens_used=-5,
            cpu_seconds=-1.0,
            artifacts=None,
            detail={"d": 1},
            summary={"s": 2},
            metrics={"m": 3},
        )
    )
    assert clamped.tokens_used == 0 and clamped.cpu_seconds == 0.0
    assert clamped.detail == {"d": 1, "s": 2, "m": 3}
    original = StepResult.ok(outputs={"o": 1})
    assert _coerce_step_result(original) is original


async def test_engine_accepts_handler_uses_override() -> None:
    handler = RecordingHandler("custom")
    workflow = make_workflow(
        steps=[
            make_step(
                id="s1",
                type=StepType.LLM_INFER,
                uses="common.custom_handler",
            )
        ]
    )
    engine = WorkflowEngine({"custom_handler": handler}, MemoryCheckpointStore())
    run = await engine.run(workflow, make_task(), WorkflowContext(task=make_task()))
    assert run.is_complete
    assert len(handler.calls) == 1


async def test_resume_rejects_incompatible_checkpoints_and_restarts() -> None:
    store = MemoryCheckpointStore()
    handler = RecordingHandler("fetch_context")
    engine = WorkflowEngine(
        {"fetch_context": handler, "llm_infer": RecordingHandler("llm_infer")},
        store,
    )
    task = make_task()
    workflow = make_workflow()
    uri = "memory://checkpoints/seed"
    payloads = [
        b"not-json",
        json.dumps({"workflow_id": "other"}).encode(),
        json.dumps(
            {"workflow_id": "US-999", "workflow_version": 99, "params_hash": "x"}
        ).encode(),
        json.dumps(
            {
                "workflow_id": "US-999",
                "workflow_version": 1,
                "params_hash": "x",
                "run": {},
            }
        ).encode(),
        json.dumps(
            {
                "workflow_id": "US-999",
                "workflow_version": 1,
                "params_hash": _params_hash(task.params),
                "run": {
                    "task_id": task.id,
                    "workflow_id": "US-999",
                    "step_states": {"nope": "done"},
                    "started_at": datetime.now(UTC).isoformat(),
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                "outputs": {},
            }
        ).encode(),
    ]
    for blob in payloads:
        store.blobs[uri] = blob
        resumed = task.model_copy(update={"checkpoint_uri": uri})
        run = await engine.run(workflow, resumed, WorkflowContext(task=resumed))
        assert run.is_complete
    assert len(handler.calls) == len(payloads)


async def test_task_params_distribution_wins_over_definition() -> None:
    distributor = FakeDistributor()
    task = make_task(params={"distribution": [{"kind": "console"}]})
    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
        distributor=distributor,
    )
    workflow = make_workflow(
        distribution=[DistributionTarget(kind="console")]
    )
    await engine.run(workflow, task, WorkflowContext(task=task, params=task.params))
    assert distributor.planned[0].params["distribution"] == [{"kind": "console"}]


async def test_notification_and_audit_outages_do_not_mask_success() -> None:
    class BrokenNotifier:
        async def notify(self, uid, event, payload):
            raise RuntimeError("notifier down")

    class BrokenAudit:
        async def append(self, entry):
            raise RuntimeError("audit down")

    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
        notifier=BrokenNotifier(),
        audit=BrokenAudit(),
    )
    task = make_task()
    run = await engine.run(make_workflow(), task, WorkflowContext(task=task))
    assert run.is_complete


async def test_runner_supports_sync_context_factory() -> None:
    workflow = make_workflow()
    task = make_task()

    class Catalog:
        def find(self, current):
            return workflow

    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
    )
    runner = WorkflowRunner(
        Catalog(),
        engine,
        context_factory=lambda current: WorkflowContext(
            task=current, params=current.params
        ),
    )
    run = await runner.on_admitted(task)
    assert run is not None and run.is_complete


async def test_drain_check_exception_is_ignored() -> None:
    def broken() -> bool:
        raise RuntimeError("signal source down")

    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
    )
    task = make_task()
    run = await engine.run(
        make_workflow(), task, WorkflowContext(task=task, drain_check=broken)
    )
    assert run.is_complete


async def test_drain_before_first_step_marks_pending_and_checkpoints() -> None:
    store = MemoryCheckpointStore()
    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        store,
    )
    task = make_task()
    with pytest.raises(WorkflowDrained) as caught:
        await engine.run(
            make_workflow(),
            task,
            WorkflowContext(task=task, drain_check=lambda: True),
        )
    assert caught.value.step_id == "s1"
    assert caught.value.run.current_step == "s1"
    assert caught.value.run.checkpoint_uri is not None


def test_context_ref_accepts_definition_mapping_form() -> None:
    ref = ContextRef.model_validate(
        {
            "kind": "mcp",
            "ref": "gitlab#list_repos",
            "server": "gitlab",
            "tool": "list_repos",
            "read_only": True,
        }
    )
    assert ref.uri == "mcp:gitlab#list_repos"
    assert ref.kind == "mcp"
    assert ref.server == "gitlab"
    snapshot = ContextRef.model_validate(
        {"kind": "snapshot", "ref": "s3://bucket/input.tar"}
    )
    assert snapshot.uri == "s3://bucket/input.tar"


def test_l4_checks_declared_distribution_kinds() -> None:
    from pydantic import ValidationError as PydanticValidationError

    with pytest.raises(PydanticValidationError):
        make_workflow(clearance="L4", distribution_kinds=["git_push"])


def test_workflow_run_tracks_pending_and_failed_steps() -> None:
    workflow = make_workflow()
    run = WorkflowRun.initial("task-1", workflow, datetime.now(UTC))
    assert run.pending_steps == ("s1", "s2")
    failed = run.with_step_state("s1", "failed", datetime.now(UTC))
    assert failed.failed_steps == ("s1",)
    with pytest.raises(ValidationError):
        run.with_step_state("unknown", "done", datetime.now(UTC))
    with pytest.raises(ValidationError):
        run.with_step_state("s1", "bogus", datetime.now(UTC))
    with pytest.raises(ValidationError):
        run.with_current_step("unknown", datetime.now(UTC))


def test_declarative_schema_optional_default_and_numeric_types() -> None:
    workflow = make_workflow(
        params_schema={
            "count": {"type": "int"},
            "ratio": {"type": "float", "optional": True},
            "flag": {"type": "bool", "default": True},
            "items": {"type": "list[int]", "len": "1..2"},
            "maybe": {"type": "str|null"},
        }
    )
    valid = {"count": 1, "items": [1, 2]}
    assert validate_workflow_params(workflow, valid) == valid
    for bad in (
        {"count": True, "items": [1]},
        {"count": 1, "ratio": "x", "items": [1]},
        {"count": 1, "flag": 1, "items": [1]},
        {"count": 1, "items": ["a"]},
    ):
        with pytest.raises(ValidationError):
            validate_workflow_params(workflow, bad)


def test_workflow_run_rejects_naive_timestamps() -> None:
    with pytest.raises(ValidationError):
        WorkflowRun(
            task_id="t",
            workflow_id="US-1",
            step_states={},
            started_at=datetime(2026, 1, 1),
            updated_at=datetime(2026, 1, 1),
        )