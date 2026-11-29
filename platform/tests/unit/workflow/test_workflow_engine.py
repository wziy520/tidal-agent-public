"""Shared engine tests: DAG, parallelism, checkpoint/resume, retry, drain,
approval suspension, distribution, notification and audit (spec 13 section 8)."""

from __future__ import annotations

import asyncio

import pytest

from services.runner.workflow_engine import (
    EXIT_DRAINED,
    WorkflowConfigurationError,
    WorkflowContext,
    WorkflowDrained,
    WorkflowEngine,
    WorkflowFailed,
    WorkflowSuspended,
)
from tests.unit.workflow.conftest import (
    FakeAudit,
    FakeDistributor,
    FakeNotifier,
    MemoryCheckpointStore,
    RecordingHandler,
    StepClock,
    make_step,
    make_task,
    make_workflow,
)
from tidal.distribution import DistributionTarget
from tidal.workflow import StepResult, StepType


def _ctx(task, *, drain=None):
    return WorkflowContext(
        task=task,
        params=task.params,
        drain_check=drain or (lambda: False),
    )


async def test_runs_steps_in_topological_order() -> None:
    order: list[str] = []

    class OrderedHandler(RecordingHandler):
        async def execute(self, step, ctx):
            order.append(step.id)
            return await super().execute(step, ctx)

    handlers = {
        "fetch_context": OrderedHandler("fetch_context"),
        "llm_infer": OrderedHandler("llm_infer"),
    }
    engine = WorkflowEngine(handlers, MemoryCheckpointStore())
    run = await engine.run(make_workflow(), make_task(), _ctx(make_task()))
    assert order == ["s1", "s2"]
    assert run.is_complete
    assert run.step_states == {"s1": "done", "s2": "done"}


async def test_independent_steps_execute_concurrently() -> None:
    handler = RecordingHandler("fetch_context")

    async def slow_execute(step, ctx):
        handler.active += 1
        handler.max_active = max(handler.max_active, handler.active)
        try:
            await asyncio.sleep(0.01)
            return StepResult.ok(outputs={"value": step.id})
        finally:
            handler.active -= 1

    handler.execute = slow_execute  # type: ignore[method-assign]
    workflow = make_workflow(
        steps=[
            make_step(id="a", type=StepType.FETCH_CONTEXT),
            make_step(id="b", type=StepType.FETCH_CONTEXT),
            make_step(
                id="c",
                type=StepType.LLM_INFER,
                depends_on=["a", "b"],
            ),
        ]
    )
    handlers = {"fetch_context": handler, "llm_infer": handler}
    engine = WorkflowEngine(handlers, MemoryCheckpointStore(), max_parallel=2)
    run = await engine.run(workflow, make_task(), _ctx(make_task()))
    assert handler.max_active == 2
    assert run.is_complete


async def test_dependency_outputs_are_resolved_into_step_inputs() -> None:
    seen: dict[str, object] = {}

    class Producer(RecordingHandler):
        async def execute(self, step, ctx):
            return StepResult.ok(outputs={"workdir": "/workspace/s1"})

    class Consumer(RecordingHandler):
        async def execute(self, step, ctx):
            seen["workdir"] = step.inputs.get("workdir")
            return StepResult.ok(outputs={"completion": "done"})

    handlers = {"fetch_context": Producer("fetch_context"), "llm_infer": Consumer("llm_infer")}
    workflow = make_workflow(
        steps=[
            make_step(id="s1", type=StepType.FETCH_CONTEXT),
            make_step(
                id="s2",
                type=StepType.LLM_INFER,
                depends_on=["s1"],
                inputs={"workdir": "s1.workdir"},
            ),
        ]
    )
    await WorkflowEngine(handlers, MemoryCheckpointStore()).run(
        workflow, make_task(), _ctx(make_task())
    )
    assert seen["workdir"] == "/workspace/s1"


async def test_checkpoint_is_written_after_each_step() -> None:
    store = MemoryCheckpointStore()
    clock = StepClock()
    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        store,
        clock=clock.now,
    )
    run = await engine.run(make_workflow(), make_task(), _ctx(make_task()))
    steps_written = [step for _task, step in store.writes]
    assert 1 in steps_written and 2 in steps_written
    assert run.checkpoint_uri is not None
    blob = store.decode(run.checkpoint_uri)
    assert blob["workflow_id"] == "US-999"
    assert blob["run"]["step_states"] == {"s1": "done", "s2": "done"}


async def test_drain_at_step_boundary_raises_exit_75_and_checkpoints() -> None:
    store = MemoryCheckpointStore()
    flag = {"value": False}

    class DrainAfter(RecordingHandler):
        async def execute(self, step, ctx):
            result = await super().execute(step, ctx)
            flag["value"] = True
            return result

    fetch = DrainAfter("fetch_context")
    infer = RecordingHandler("llm_infer")
    engine = WorkflowEngine(
        {"fetch_context": fetch, "llm_infer": infer},
        store,
    )
    with pytest.raises(WorkflowDrained) as caught:
        await engine.run(
            make_workflow(), make_task(), _ctx(make_task(), drain=lambda: flag["value"])
        )
    exc = caught.value
    assert exc.exit_code == EXIT_DRAINED == 75
    assert exc.step_id == "s2"
    assert exc.run.step_states["s1"] == "done"
    assert exc.run.step_states["s2"] == "pending"
    assert exc.run.current_step == "s2"
    assert exc.run.checkpoint_uri is not None
    assert infer.calls == []


async def test_resume_skips_completed_steps_and_reuses_outputs() -> None:
    store = MemoryCheckpointStore()
    flag = {"value": False}

    class DrainAfter(RecordingHandler):
        async def execute(self, step, ctx):
            result = StepResult.ok(outputs={"workdir": "/workspace/s1"})
            flag["value"] = True
            return result

    workflow = make_workflow(
        steps=[
            make_step(id="s1", type=StepType.FETCH_CONTEXT),
            make_step(
                id="s2",
                type=StepType.LLM_INFER,
                depends_on=["s1"],
                inputs={"workdir": "s1.workdir"},
            ),
        ]
    )
    first_engine = WorkflowEngine(
        {
            "fetch_context": DrainAfter("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        store,
        retry_backoff_s=0.0,
    )
    task = make_task()
    with pytest.raises(WorkflowDrained) as caught:
        await first_engine.run(
            workflow, task, _ctx(task, drain=lambda: flag["value"])
        )
    checkpoint_uri = caught.value.run.checkpoint_uri
    assert checkpoint_uri is not None

    seen: dict[str, object] = {}
    producer = RecordingHandler("fetch_context")
    consumer = RecordingHandler("llm_infer")

    original = consumer.execute

    async def capture(step, ctx):
        seen["workdir"] = step.inputs.get("workdir")
        return await original(step, ctx)

    consumer.execute = capture  # type: ignore[method-assign]
    second_engine = WorkflowEngine(
        {"fetch_context": producer, "llm_infer": consumer}, store
    )
    resumed_task = task.model_copy(update={"checkpoint_uri": checkpoint_uri})
    run = await second_engine.run(workflow, resumed_task, _ctx(resumed_task))
    assert producer.calls == []
    assert len(consumer.calls) == 1
    assert seen["workdir"] == "/workspace/s1"
    assert run.is_complete


async def test_retry_succeeds_after_transient_failures() -> None:
    handler = RecordingHandler(
        "fetch_context",
        results=[
            StepResult.retryable("boom"),
            StepResult.retryable("boom"),
            StepResult.ok(outputs={"value": "third"}),
        ],
    )
    workflow = make_workflow(
        steps=[make_step(id="s1", type=StepType.FETCH_CONTEXT, retry=2)]
    )
    engine = WorkflowEngine({"fetch_context": handler}, MemoryCheckpointStore())
    run = await engine.run(workflow, make_task(), _ctx(make_task()))
    assert len(handler.calls) == 3
    assert run.step_states["s1"] == "done"


async def test_retry_exhaustion_fails_workflow_and_skips_downstream() -> None:
    failing = RecordingHandler(
        "fetch_context", result=StepResult.retryable("still down")
    )
    downstream = RecordingHandler("llm_infer")
    workflow = make_workflow(
        steps=[
            make_step(id="s1", type=StepType.FETCH_CONTEXT, retry=1),
            make_step(id="s2", type=StepType.LLM_INFER, depends_on=["s1"]),
        ]
    )
    engine = WorkflowEngine(
        {"fetch_context": failing, "llm_infer": downstream},
        MemoryCheckpointStore(),
    )
    with pytest.raises(WorkflowFailed) as caught:
        await engine.run(workflow, make_task(), _ctx(make_task()))
    exc = caught.value
    assert exc.step_id == "s1"
    assert exc.run.step_states["s1"] == "failed"
    assert exc.run.step_states["s2"] == "skipped"
    assert len(failing.calls) == 2
    assert downstream.calls == []


async def test_fatal_result_is_not_retried() -> None:
    handler = RecordingHandler("fetch_context", result=StepResult.fatal("bad"))
    workflow = make_workflow(
        steps=[make_step(id="s1", type=StepType.FETCH_CONTEXT, retry=3)]
    )
    with pytest.raises(WorkflowFailed):
        await WorkflowEngine(
            {"fetch_context": handler}, MemoryCheckpointStore()
        ).run(workflow, make_task(), _ctx(make_task()))
    assert len(handler.calls) == 1


async def test_unexpected_exception_is_fatal() -> None:
    class Exploding(RecordingHandler):
        async def execute(self, step, ctx):
            self.calls.append((step, ctx))
            raise ValueError("kaboom")

    handler = Exploding("fetch_context")
    with pytest.raises(WorkflowFailed) as caught:
        await WorkflowEngine(
            {
                "fetch_context": handler,
                "llm_infer": RecordingHandler("llm_infer"),
            },
            MemoryCheckpointStore(),
        ).run(make_workflow(), make_task(), _ctx(make_task()))
    assert len(handler.calls) == 1
    assert "kaboom" in (caught.value.error or "")


async def test_preempted_result_does_not_consume_retry() -> None:
    handler = RecordingHandler(
        "fetch_context", results=[StepResult.preempted({"reason": "drain"})]
    )
    workflow = make_workflow(
        steps=[make_step(id="s1", type=StepType.FETCH_CONTEXT, retry=5)]
    )
    with pytest.raises(WorkflowDrained):
        await WorkflowEngine(
            {"fetch_context": handler}, MemoryCheckpointStore()
        ).run(workflow, make_task(), _ctx(make_task()))
    assert len(handler.calls) == 1


async def test_approval_gate_suspends_and_notifies(clock) -> None:
    store = MemoryCheckpointStore()
    notifier = FakeNotifier()
    gate = RecordingHandler(
        "approval_gate",
        result=StepResult.suspended({"approval_id": "ap-1", "policy": "two_party"}),
    )
    workflow = make_workflow(
        steps=[
            make_step(id="s1", type=StepType.APPROVAL_GATE),
            make_step(id="s2", type=StepType.NOTIFY, depends_on=["s1"]),
        ]
    )
    engine = WorkflowEngine(
        {"approval_gate": gate, "notify": RecordingHandler("notify")},
        store,
        notifier=notifier,
        clock=clock.now,
    )
    with pytest.raises(WorkflowSuspended) as caught:
        await engine.run(workflow, make_task(), _ctx(make_task()))
    exc = caught.value
    assert exc.step_id == "s1"
    assert exc.detail["approval_id"] == "ap-1"
    assert exc.run.step_states["s1"] == "pending"
    assert exc.run.current_step == "s1"
    assert exc.run.checkpoint_uri is not None
    assert [event for _uid, event, _payload in notifier.events] == [
        "approval.required"
    ]


async def test_artifacts_distribution_notification_and_audit(clock) -> None:
    store = MemoryCheckpointStore()
    distributor = FakeDistributor()
    notifier = FakeNotifier()
    audit = FakeAudit()
    handlers = {
        "fetch_context": RecordingHandler(
            "fetch_context", result=StepResult.ok(artifacts={"report": "s3://r"})
        ),
        "llm_infer": RecordingHandler("llm_infer"),
    }
    workflow = make_workflow(
        distribution=[DistributionTarget(kind="console")],
    )
    engine = WorkflowEngine(
        handlers,
        store,
        distributor=distributor,
        notifier=notifier,
        audit=audit,
        clock=clock.now,
    )
    task = make_task()
    run = await engine.run(workflow, task, _ctx(task))
    assert run.artifacts["report"] == "s3://r"
    assert distributor.planned
    assert distributor.planned[0].params["distribution"] == [{"kind": "console", "host": None, "repo": None, "branch": None, "create_mr": True, "mr_title": None, "path_prefix": None, "webhook_url": None}]
    assert distributor.executed == ["d-0"]
    assert run.artifacts["distribution:d-0"] == "console://d-0"
    assert notifier.events[-1][1] == "task.succeeded"
    actions = [entry.action for entry in audit.entries]
    assert "workflow.started" in actions
    assert "workflow.step.completed" in actions
    assert "workflow.completed" in actions


async def test_distribution_failure_is_recorded_but_workflow_succeeds() -> None:
    distributor = FakeDistributor()
    distributor.fail = RuntimeError("host down")
    audit = FakeAudit()
    engine = WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
        distributor=distributor,
        audit=audit,
    )
    task = make_task()
    run = await engine.run(make_workflow(), task, _ctx(task))
    assert run.is_complete
    assert run.artifacts["distribution:d-0"] == "failed"
    assert "workflow.distribution.failed" in [
        entry.action for entry in audit.entries
    ]


async def test_missing_handler_fails_fast() -> None:
    engine = WorkflowEngine({}, MemoryCheckpointStore())
    with pytest.raises(WorkflowConfigurationError) as caught:
        await engine.run(make_workflow(), make_task(), _ctx(make_task()))
    assert "fetch_context" in str(caught.value)


async def test_domain_handler_resolved_by_uses_name() -> None:
    domain = RecordingHandler("misra_check")
    step = make_step(id="s1", type=StepType.DOMAIN, uses="misra_check")
    workflow = make_workflow(steps=[step])
    engine = WorkflowEngine({"misra_check": domain}, MemoryCheckpointStore())
    run = await engine.run(workflow, make_task(), _ctx(make_task()))
    assert run.is_complete
    assert step.uses == "misra_check"


async def test_params_schema_is_not_enforced_by_engine() -> None:
    """Engine executes what it is given; submission validation is registry-side."""

    engine = WorkflowEngine(
        {"fetch_context": RecordingHandler("fetch_context")},
        MemoryCheckpointStore(),
    )
    workflow = make_workflow(
        steps=[make_step(id="s1", type=StepType.FETCH_CONTEXT)],
        params_schema={"type": "object", "required": ["missing"]},
    )
    run = await engine.run(workflow, make_task(), _ctx(make_task()))
    assert run.is_complete