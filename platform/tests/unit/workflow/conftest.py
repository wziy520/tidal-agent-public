"""Shared fakes for workflow framework tests (spec 13 section 8)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tidal.distribution import DistributionTarget
from tidal.models import Task, TaskType
from tidal.workflow import (
    ContextRef,
    StepDef,
    StepResult,
    StepStatus,
    StepType,
    WorkflowDef,
)

FIXED_NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)


class StepClock:
    """Deterministic clock that advances on every read."""

    def __init__(self, start: datetime = FIXED_NOW, step: timedelta = timedelta(seconds=1)):
        self._now = start
        self._step = step

    def now(self) -> datetime:
        current = self._now
        self._now = current + self._step
        return current

    def peek(self) -> datetime:
        return self._now


@pytest.fixture
def clock() -> StepClock:
    return StepClock()


def make_task(**overrides: Any) -> Task:
    data: dict[str, Any] = {
        "id": "task-" + "a" * 26,
        "tenant_id": "tenant-1",
        "owner_uid": "u-1",
        "task_type": TaskType.CODE_EVAL,
        "title": "Workflow test task",
        "params": {},
        "created_at": FIXED_NOW,
        "updated_at": FIXED_NOW,
    }
    data.update(overrides)
    return Task(**data)


def make_step(**overrides: Any) -> StepDef:
    data: dict[str, Any] = {
        "id": "s1",
        "type": StepType.FETCH_CONTEXT,
        "outputs": ["bundle"],
    }
    data.update(overrides)
    return StepDef(**data)


def make_workflow(**overrides: Any) -> WorkflowDef:
    data: dict[str, Any] = {
        "id": "US-999",
        "title": "Workflow under test",
        "task_type": TaskType.CODE_EVAL,
        "params_schema": {},
        "context_refs": [ContextRef(uri="mcp://gitlab/list_repos")],
        "steps": [
            make_step(id="s1", type=StepType.FETCH_CONTEXT),
            make_step(id="s2", type=StepType.LLM_INFER, depends_on=["s1"]),
        ],
        "distribution": [DistributionTarget(kind="console")],
        "notification": {"events": ["task.succeeded"]},
        "clearance": "L2",
    }
    data.update(overrides)
    return WorkflowDef(**data)


class RecordingHandler:
    """Fake StepHandler recording calls and returning scripted results."""

    def __init__(
        self,
        name: str,
        result: StepResult | None = None,
        results: list[StepResult] | None = None,
    ) -> None:
        self.name = name
        self.result = result or StepResult.ok(outputs={"value": name})
        self.results = list(results or [])
        self.calls: list[tuple[StepDef, Any]] = []
        self.active = 0
        self.max_active = 0

    def _next(self) -> StepResult:
        if self.results:
            return self.results.pop(0)
        return self.result

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        import asyncio

        self.calls.append((step, ctx))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            return self._next()
        finally:
            self.active -= 1


class MemoryCheckpointStore:
    """In-memory CheckpointStore with URI-addressable blobs."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.writes: list[tuple[str, int]] = []

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        uri = f"memory://checkpoints/{task_id}/{step}"
        self.blobs[uri] = blob
        self.writes.append((task_id, step))
        return uri

    async def get(self, uri: str) -> bytes:
        return self.blobs[uri]

    def decode(self, uri: str) -> dict[str, Any]:
        return json.loads(self.blobs[uri])


class FakeDistributor:
    def __init__(self) -> None:
        self.planned: list[Task] = []
        self.executed: list[str] = []
        self.fail: Exception | None = None

    async def plan(self, task: Task):
        from tidal.distribution import DistributionRecord

        self.planned.append(task)
        targets = [
            DistributionTarget.model_validate(item)
            for item in task.params.get("distribution", [])
        ] or [DistributionTarget(kind="console")]
        return [
            DistributionRecord(
                id=f"d-{index}",
                task_id=task.id,
                owner_uid=task.owner_uid,
                target=target,
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
            )
            for index, target in enumerate(targets)
        ]

    async def execute(self, record_id: str):
        if self.fail is not None:
            raise self.fail
        from tidal.distribution import DistributionRecord

        self.executed.append(record_id)
        return DistributionRecord(
            id=record_id,
            task_id="task",
            owner_uid="u-1",
            target=DistributionTarget(kind="console"),
            state="delivered",
            result_ref=f"console://{record_id}",
            created_at=FIXED_NOW,
            updated_at=FIXED_NOW,
        )


class FakeNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.events.append((uid, event, payload))


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    async def append(self, entry: Any) -> str:
        self.entries.append(entry)
        return entry.hash

    async def query(self, tenant_id, page, limit):  # pragma: no cover - protocol fill
        return self.entries, len(self.entries)


def ok(value: Any = None, artifacts: Mapping[str, str] | None = None) -> StepResult:
    outputs = {"value": value} if value is not None else {"value": "ok"}
    return StepResult(
        status=StepStatus.SUCCEEDED,
        outputs=dict(outputs),
        artifacts=dict(artifacts or {}),
    )