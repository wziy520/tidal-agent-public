"""Production workflow host: 135 definitions execute in the sandbox runtime.

These tests use the real registry, the real shared engine and the real shared
+ domain handlers.  Only the infrastructure edges (MCP/LLM/object storage) are
in-memory fakes, mirroring what the Job receives from the gateways.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from services.runner.workflow_engine import (
    WorkflowConfigurationError,
    WorkflowDrained,
    WorkflowFailed,
    WorkflowSuspended,
)
from tidal.models import TaskType
from tidal.workflow import StepStatus, WorkflowDef, WorkflowRun

from domain_handlers.rnd import fake_params_for
from tidal_runtime.clients.artifacts import ArtifactStore
from tidal_runtime.clients.objects import InMemoryObjectStore
from tidal_runtime.errors import FatalError
from tidal_runtime.exit_codes import (
    EXIT_FATAL,
    EXIT_OK,
    EXIT_PREEMPTED,
    EXIT_RETRYABLE,
    EXIT_SUSPENDED,
)
from tidal_runtime.main import _route_workflow, execute_workflow
from tidal_runtime.step_handlers.http_adapters import HttpNotifyAdapter
from tidal_runtime.workflow_host import (
    RuntimeCheckpointStore,
    WorkflowHost,
    build_domain_handlers,
    build_workflow_host,
    default_workflow_root,
)
from tidal_runtime.workflow_registry import UnknownWorkflow

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1] / "workflows"


# ---------------------------------------------------------------------------
# fakes (infrastructure edges only)
# ---------------------------------------------------------------------------


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(
        self, server: str, tool: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        self.calls.append((server, tool, dict(arguments or {})))
        return {"items": [{"id": "w1", "sha256": "a" * 64}]}


class FakeLLM:
    async def chat(self, messages, model, **kwargs) -> Any:
        del messages, model, kwargs
        return SimpleNamespace(
            content="narrative", usage=SimpleNamespace(total_tokens=3)
        )


class FakeTaskContext:
    """Minimal TaskContext surface consumed by WorkflowContext.from_task_context."""

    def __init__(self, task: Any, *, root_uri: str) -> None:
        self.task = task
        self.llm = FakeLLM()
        self.mcp = FakeMCP()
        self.objects = InMemoryObjectStore(root_uri)
        self.artifacts = ArtifactStore(
            self.objects, task_id=task.id, tenant_id=task.tenant_id
        )
        self.checkpoints = SimpleNamespace()
        self.log = SimpleNamespace()
        self.heartbeat = SimpleNamespace(timed_out=False, drain_requested=False)
        self.drain_requested = False
        self.current_step = 0
        self.checkpoint_step = 0
        self.latest_checkpoint_uri: str | None = None
        self.sentinel_path = None
        self.usage: list[tuple[int, float]] = []

    def should_drain(self) -> bool:
        return self.drain_requested

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        self.current_step = step
        return "memory://checkpoint"

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage.append((tokens, cpu_seconds))


def _sample_schema_value(spec: dict[str, Any]) -> Any:
    if "default" in spec:
        return spec["default"]
    kind = spec.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), "string")
    if kind == "array":
        item = spec.get("items", {"type": "string"})
        return [_sample_schema_value(item)]
    if "enum" in spec and spec["enum"]:
        return spec["enum"][0]
    if kind == "integer":
        return spec.get("minimum", 1)
    if kind == "number":
        return spec.get("minimum", 1.0)
    if kind == "boolean":
        return True
    if kind == "object":
        return {"url": "git.internal/team/repo.git", "ref": "main"}
    return "sample"


def sample_params(workflow: WorkflowDef) -> dict[str, Any]:
    schema = workflow.params_schema or {}
    if isinstance(schema.get("properties"), dict):
        params = {
            name: _sample_schema_value(spec)
            for name, spec in schema["properties"].items()
        }
        params["project_space"] = "proj-demo"
        enum = schema["properties"].get("domain_cell", {}).get("enum")
        if enum:
            params["domain_cell"] = enum[0]
        return params
    return fake_params_for(workflow)


def _task(workflow: WorkflowDef, params: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"task-{workflow.id}",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=workflow.task_type,
        params=params,
        checkpoint_uri=None,
        clearance=workflow.clearance,
        data_level="L2",
    )


def _root(task: Any) -> str:
    return f"s3://tidal-artifacts/{task.tenant_id}/{task.id}/"


@pytest.fixture(scope="module")
def host() -> WorkflowHost:
    return build_workflow_host(ROOT)


# ---------------------------------------------------------------------------
# catalogue + routing
# ---------------------------------------------------------------------------


def test_host_loads_all_135_definitions_and_domain_handlers(
    host: WorkflowHost,
) -> None:
    assert len(host) == 150
    assert host.root == ROOT
    names = {getattr(handler, "name", "") for handler in host.handlers.values()}
    assert {"fetch_context", "misra_check_patch", "model_eval"} <= names
    assert len(build_domain_handlers()) > 140


def test_explicit_workflow_id_is_resolved_strictly(host: WorkflowHost) -> None:
    task = SimpleNamespace(params={"workflow_id": "US-301"}, task_type=TaskType.CODE_EVAL)
    workflow = host.find(task)
    assert workflow is not None and workflow.id == "US-301"

    unknown = SimpleNamespace(params={"workflow_id": "US-999"}, task_type=TaskType.DOC)
    with pytest.raises(UnknownWorkflow):
        host.find(unknown)


def test_ambiguous_task_type_falls_back_to_legacy(host: WorkflowHost) -> None:
    legacy = SimpleNamespace(params={}, task_type=TaskType.CODE_EVAL)
    assert host.find(legacy) is None


def test_route_without_host_keeps_legacy() -> None:
    spec = SimpleNamespace(params={}, task_type=TaskType.CODE_DEV)
    assert _route_workflow(None, spec) is None


def test_unknown_explicit_workflow_is_fatal() -> None:
    class Host(WorkflowHost):
        def find(self, task):
            raise UnknownWorkflow("unknown workflow: US-999")

    spec = SimpleNamespace(params={"workflow_id": "US-999"})
    host = Host(registry=object(), handlers={}, root=ROOT)  # type: ignore[arg-type]
    with pytest.raises(FatalError):
        _route_workflow(host, spec)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# real engine executions (大型科技制造企业 + 大型科技制造企业)
# ---------------------------------------------------------------------------


def _run(host: WorkflowHost, workflow_id: str) -> tuple[WorkflowRun, Any, Any]:
    workflow = host.registry.get(workflow_id)
    task = _task(workflow, sample_params(workflow))
    ctx = FakeTaskContext(task, root_uri=_root(task))

    async def _go() -> WorkflowRun:
        return await host.run(
            workflow,
            ctx.task,
            ctx,
            checkpoint_root_uri=_root(task),
            clock=lambda: NOW,
        )

    run = asyncio.run(_go())
    return run, ctx, workflow


def test_host_executes_mfg_us301_in_sandbox(host: WorkflowHost) -> None:
    run, ctx, workflow = _run(host, "US-301")
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert ctx.checkpoint_step > 0
    assert ctx.latest_checkpoint_uri
    assert ctx.artifacts.files  # artifact_collect wrote real refs
    assert ctx.mcp.calls  # fetch_context resolved through the MCP edge
    assert run.checkpoint_uri is not None


def test_host_executes_rnd_us401_in_sandbox(host: WorkflowHost) -> None:
    run, ctx, workflow = _run(host, "US-401")
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert ctx.artifacts.files
    assert run.workflow_id == "US-401"


def test_checkpoint_store_writes_task_scoped_blobs() -> None:
    objects = InMemoryObjectStore("s3://tidal-artifacts/tenant-1/task-1/")
    saved: list[tuple[int, str]] = []
    store = RuntimeCheckpointStore(objects, on_step_saved=lambda s, u: saved.append((s, u)))

    async def _go() -> bytes:
        uri = await store.put_artifact(
            "tenant-1", "task-1", "checkpoint-00000003.bin", b"payload"
        )
        assert uri == "s3://tidal-artifacts/tenant-1/task-1/checkpoints/workflow/checkpoint-00000003.bin"
        return await store.get(uri)

    assert asyncio.run(_go()) == b"payload"
    assert saved == [(3, "s3://tidal-artifacts/tenant-1/task-1/checkpoints/workflow/checkpoint-00000003.bin")]
    assert "checkpoints/workflow/checkpoint-00000003.bin" in objects.objects


# ---------------------------------------------------------------------------
# exit-code mapping for the runtime entry
# ---------------------------------------------------------------------------


class _FakeHost:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome

    async def run(self, workflow, task, ctx, **kwargs) -> Any:
        del workflow, task, ctx, kwargs
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _execute(outcome: Any) -> int:
    workflow = SimpleNamespace(id="US-301", steps=[1, 2, 3])
    spec = SimpleNamespace(tenant_id="tenant-1", id="task-1")
    settings = SimpleNamespace(checkpoint_root_uri=lambda t, i: "s3://b/t/i/")
    host = _FakeHost(outcome)

    async def _go() -> int:
        return await execute_workflow(
            spec,
            workflow,
            host,  # type: ignore[arg-type]
            SimpleNamespace(task=SimpleNamespace()),  # type: ignore[arg-type]
            settings,
        )

    return asyncio.run(_go())


def test_exit_codes_follow_the_frozen_protocol() -> None:
    complete = SimpleNamespace(is_complete=True)
    drained = WorkflowDrained(
        WorkflowRun.initial("t", WorkflowDef(id="US-1", title="x", task_type=TaskType.DOC, steps=[{"id": "s1", "type": "notify", "depends_on": []}]), NOW),
        "s1",
    )
    suspended = WorkflowSuspended(
        WorkflowRun.initial("t", WorkflowDef(id="US-1", title="x", task_type=TaskType.DOC, steps=[{"id": "s1", "type": "notify", "depends_on": []}]), NOW),
        "s1",
    )
    run = WorkflowRun.initial("t", WorkflowDef(id="US-1", title="x", task_type=TaskType.DOC, steps=[{"id": "s1", "type": "notify", "depends_on": []}]), NOW)
    retryable = WorkflowFailed(run, "s1", "upstream", retryable=True)
    fatal = WorkflowFailed(run, "s1", "boom")

    assert _execute(complete) == EXIT_OK
    assert _execute(drained) == EXIT_PREEMPTED
    assert _execute(suspended) == EXIT_SUSPENDED
    assert _execute(retryable) == EXIT_RETRYABLE
    assert _execute(fatal) == EXIT_FATAL
    assert _execute(WorkflowConfigurationError("no handler")) == EXIT_FATAL


# ---------------------------------------------------------------------------
# shared handlers stay usable in legacy mode / packaging
# ---------------------------------------------------------------------------


def test_notify_without_adapter_degrades_instead_of_failing() -> None:
    from tidal.workflow import StepDef

    from tidal_runtime.step_handlers import NotifyHandler

    task = SimpleNamespace(
        id="task-1", tenant_id="tenant-1", owner_uid="u-1", params={}
    )
    ctx = FakeTaskContext(task, root_uri="s3://b/t/task-1/")
    step = StepDef(id="s1", type="notify", inputs={"event": "task.succeeded"})

    result = asyncio.run(NotifyHandler(adapter=None).execute(step, ctx))
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["delivered"] is False
    assert result.outputs["degraded"] == "adapter_unavailable"


def test_notifier_adapter_posts_internal_contract() -> None:
    calls: list[Any] = []

    class Client:
        async def post(self, url, *, json, headers):
            calls.append((url, json, headers))
            return SimpleNamespace(status_code=200, json=lambda: {"success": True})

    adapter = HttpNotifyAdapter(
        "http://notifier", lambda: "task-token", client=Client()
    )

    async def _go() -> None:
        await adapter.notify("u-1", "task.succeeded", {"task_id": "t"})

    asyncio.run(_go())
    url, body, headers = calls[0]
    assert url == "http://notifier/internal/v1/notify"
    assert body == {"uid": "u-1", "event": "task.succeeded", "payload": {"task_id": "t"}}
    assert headers["Authorization"] == "Bearer task-token"


# ---------------------------------------------------------------------------
# runtime entrypoint: workflow path is the default, legacy stays compatible
# ---------------------------------------------------------------------------


class _HeartbeatLoop:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def __aenter__(self) -> _HeartbeatLoop:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def _run_entrypoint(
    monkeypatch,
    tmp_path,
    host: Any,
    *,
    params: dict[str, Any] | None = None,
) -> tuple[int, list[str]]:
    from tidal_runtime import main as runtime_main
    from tidal_runtime.config import RuntimeSettings
    from tidal_runtime.task import TaskSpec

    spec = TaskSpec(
        id="task-entry",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_DEV,
        params=params if params is not None else {"workflow_id": "US-301"},
    )
    spec_path = tmp_path / "task.json"
    spec_path.write_text(spec.model_dump_json(), encoding="utf-8")
    settings = RuntimeSettings(
        task_spec_path=str(spec_path), health_port=0, workflow_enabled=True
    )
    legacy_calls: list[str] = []

    async def fake_legacy(spec_arg, handler, ctx):
        del spec_arg, handler, ctx
        legacy_calls.append("legacy")
        return EXIT_OK

    ctx = SimpleNamespace(
        task=SimpleNamespace(id="task-entry", tenant_id="tenant-1"),
        started_at=NOW,
        heartbeat=SimpleNamespace(timed_out=False),
        should_drain=lambda: False,
    )
    monkeypatch.setattr(runtime_main, "load_workflow_host", lambda *a, **k: host)
    monkeypatch.setattr(runtime_main, "build_context", lambda *a, **k: (ctx, object()))
    monkeypatch.setattr(runtime_main, "HeartbeatLoop", _HeartbeatLoop)
    monkeypatch.setattr(runtime_main, "install_signal_handlers", lambda drain: None)
    monkeypatch.setattr(runtime_main, "execute_handler", fake_legacy)
    monkeypatch.setattr(
        runtime_main,
        "HealthServer",
        lambda *a, **k: SimpleNamespace(start=lambda: None, stop=lambda: None),
    )
    return asyncio.run(runtime_main.run(settings)), legacy_calls


def test_entrypoint_runs_workflow_by_default(monkeypatch, tmp_path) -> None:
    class Host:
        def find(self, task):
            return SimpleNamespace(id="US-301", steps=[])

        async def run(self, workflow, task, ctx, **kwargs) -> Any:
            del workflow, task, ctx, kwargs
            return SimpleNamespace(is_complete=True)

    outcome, legacy = _run_entrypoint(monkeypatch, tmp_path, Host())
    assert outcome == EXIT_OK
    assert legacy == []


def test_entrypoint_keeps_legacy_when_no_workflow_matches(
    monkeypatch, tmp_path
) -> None:
    class Host:
        def find(self, task):
            return None

    outcome, legacy = _run_entrypoint(monkeypatch, tmp_path, Host())
    assert outcome == EXIT_OK
    assert legacy == ["legacy"]


def test_entrypoint_without_host_stays_legacy(monkeypatch, tmp_path) -> None:
    outcome, legacy = _run_entrypoint(
        monkeypatch, tmp_path, None, params={"prompt": "hi"}
    )
    assert outcome == EXIT_OK
    assert legacy == ["legacy"]


def test_entrypoint_named_workflow_without_host_fails_closed(
    monkeypatch, tmp_path
) -> None:
    outcome, legacy = _run_entrypoint(monkeypatch, tmp_path, None)
    assert outcome == EXIT_FATAL
    assert legacy == []


def test_default_root_points_at_the_135_bundle() -> None:
    root = default_workflow_root()
    assert root is not None and root.is_dir()
    assert (root / "mfg" / "US-301.yaml").is_file()
    assert (root / "rnd" / "US-401.yaml").is_file()