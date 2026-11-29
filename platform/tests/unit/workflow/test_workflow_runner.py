"""Runner integration seam: ADMITTED task -> WorkflowDef -> engine.run."""

from __future__ import annotations

import pytest

from services.runner.workflow_engine import (
    WorkflowConfigurationError,
    WorkflowContext,
    WorkflowEngine,
    WorkflowRunner,
)
from tests.unit.workflow.conftest import (
    MemoryCheckpointStore,
    RecordingHandler,
    make_task,
    make_workflow,
)
from tidal.models import TaskType


class FakeCatalog:
    def __init__(self, workflow=None) -> None:
        self.workflow = workflow
        self.looked_up: list[object] = []

    def find(self, task):
        self.looked_up.append(task)
        return self.workflow


def _engine() -> WorkflowEngine:
    return WorkflowEngine(
        {
            "fetch_context": RecordingHandler("fetch_context"),
            "llm_infer": RecordingHandler("llm_infer"),
        },
        MemoryCheckpointStore(),
    )


async def test_runner_executes_when_catalog_finds_workflow() -> None:
    workflow = make_workflow()
    task = make_task()
    runner = WorkflowRunner(FakeCatalog(workflow), _engine())
    run = await runner.on_admitted(task, WorkflowContext(task=task, params=task.params))
    assert run is not None
    assert run.workflow_id == "US-999"
    assert run.is_complete


async def test_runner_returns_none_without_workflow() -> None:
    task = make_task()
    runner = WorkflowRunner(FakeCatalog(None), _engine())
    assert await runner.on_admitted(task) is None


async def test_runner_builds_context_lazily() -> None:
    workflow = make_workflow()
    task = make_task(task_type=TaskType.CODE_EVAL)
    built: list[object] = []

    async def factory(current):
        built.append(current)
        return WorkflowContext(task=current, params=current.params)

    runner = WorkflowRunner(FakeCatalog(workflow), _engine(), context_factory=factory)
    run = await runner.on_admitted(task)
    assert built == [task]
    assert run is not None and run.is_complete


async def test_runner_requires_context_or_factory() -> None:
    task = make_task()
    runner = WorkflowRunner(FakeCatalog(make_workflow()), _engine())
    with pytest.raises(WorkflowConfigurationError):
        await runner.on_admitted(task)