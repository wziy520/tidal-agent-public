"""Fixtures for agent-runtime tests.

The runtime lives outside the platform package, so its source root is added to
``sys.path`` here (the production image installs it as a wheel).
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

RUNTIME_ROOT = Path(__file__).resolve().parents[4] / "agent-runtime"
if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

from tidal_runtime.clients.artifacts import ArtifactStore  # noqa: E402
from tidal_runtime.clients.checkpoints import CheckpointManager  # noqa: E402
from tidal_runtime.clients.llm import LLMResponse, LLMUsage  # noqa: E402
from tidal_runtime.clients.objects import InMemoryObjectStore  # noqa: E402
from tidal_runtime.context import (  # noqa: E402
    DrainSignal,
    HeartbeatState,
    TaskContext,
)
from tidal_runtime.task import TaskSpec, TaskView  # noqa: E402

from tidal.models import TaskType  # noqa: E402

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
TASK_ID = "7f3c9a1b" + "0" * 24


class FakeLLM:
    def __init__(self, response: str = '{"score": 1}', tokens: int = 7) -> None:
        self.response = response
        self.tokens = tokens
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages, model, **kwargs) -> LLMResponse:
        self.calls.append({"messages": list(messages), "model": model, **kwargs})
        return LLMResponse(
            content=self.response,
            usage=LLMUsage(total_tokens=self.tokens),
            model=model,
        )


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def call(self, server: str, tool: str, arguments: dict | None = None):
        self.calls.append((server, tool, arguments or {}))
        return {"content": "ok"}


def make_spec(
    task_type: TaskType,
    params: dict[str, Any],
    *,
    task_id: str = TASK_ID,
    tenant_id: str = "10086",
    model_alias: str = "deepseek-v4.1-flash-1017",
    allowed_mcp_tools: tuple[str, ...] = (),
) -> TaskSpec:
    return TaskSpec(
        id=task_id,
        tenant_id=tenant_id,
        task_type=task_type,
        title="runtime test",
        params=params,
        model_alias=model_alias,
        allowed_mcp_tools=allowed_mcp_tools,
    )


def make_store(spec: TaskSpec | None = None) -> InMemoryObjectStore:
    tenant = spec.tenant_id if spec else "10086"
    task = spec.id if spec else TASK_ID
    return InMemoryObjectStore(root_uri=f"s3://tidal-artifacts/{tenant}/{task}/")


def make_ctx(
    spec: TaskSpec,
    *,
    store: InMemoryObjectStore | None = None,
    llm: Any = None,
    mcp: Any = None,
    drain: DrainSignal | None = None,
    heartbeat: HeartbeatState | None = None,
    workspace: Path | None = None,
) -> TaskContext:
    store = store or make_store(spec)
    return TaskContext(
        task=TaskView.from_spec(spec),
        llm=llm or FakeLLM(),
        mcp=mcp or FakeMCP(),
        artifacts=ArtifactStore(
            store, task_id=spec.id, tenant_id=spec.tenant_id, clock=lambda: NOW
        ),
        checkpoints=CheckpointManager(store, spec.id, clock=lambda: NOW),
        objects=store,
        drain=drain or DrainSignal(),
        heartbeat=heartbeat or HeartbeatState(),
        sentinel_path=None,
        workspace=workspace or Path("/tmp/tidal-workspace"),
        started_at=NOW,
    )


@pytest.fixture
def spec() -> TaskSpec:
    return make_spec(
        TaskType.CODE_DEV,
        {
            "mode": "unit_test_backfill",
            "repo": {"url": "s3://tidal-artifacts/10086/repo.git"},
            "targets": ["src/a.py"],
            "rules": [],
        },
    )


@pytest.fixture
def store(spec: TaskSpec) -> InMemoryObjectStore:
    return make_store(spec)


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def ctx(spec: TaskSpec, store: InMemoryObjectStore, llm: FakeLLM, tmp_path) -> TaskContext:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "src" / "a.py").write_text("def f():\n    return 1\n")
    return make_ctx(spec, store=store, llm=llm, workspace=workspace)


@pytest.fixture
def ctx_factory(tmp_path):
    created: list[TaskContext] = []

    def factory(
        spec: TaskSpec,
        *,
        store: InMemoryObjectStore | None = None,
        llm: Any = None,
        mcp: Any = None,
        drain: DrainSignal | None = None,
        heartbeat: HeartbeatState | None = None,
    ) -> TaskContext:
        workspace = tmp_path / f"workspace-{len(created)}"
        workspace.mkdir()
        (workspace / "src").mkdir()
        (workspace / "src" / "a.py").write_text("def f():\n    return 1\n")
        context = make_ctx(
            spec,
            store=store,
            llm=llm,
            mcp=mcp,
            drain=drain,
            heartbeat=heartbeat,
            workspace=workspace,
        )
        created.append(context)
        return context

    return factory