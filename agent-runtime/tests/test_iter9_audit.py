"""Iteration 9: sandbox audit sink + code_run evidence."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

from tidal.workflow import StepDef, WorkflowDef

from tidal_runtime.clients.audit import HttpAuditSink
from tidal_runtime.step_handlers.code_run import CodeRunHandler
from tidal_runtime.workflow_host import WorkflowHost
from tidal_runtime.workflow_registry import WorkflowRegistry


class Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def append(self, entry) -> None:
        self.events.append(dict(entry))


class FakeArtifacts:
    def __init__(self) -> None:
        self.puts: list[tuple[str, bytes]] = []

    async def put(self, name: str, data: bytes) -> str:
        self.puts.append((name, data))
        return f"memory://{name}"


class Ctx:
    def __init__(self, audit=None) -> None:
        self.task = SimpleNamespace(
            id="task-1", tenant_id="t1", owner_uid="u1", params={}
        )
        self.params: dict = {}
        self.resolved_context: dict = {}
        self.step_outputs: dict = {}
        self.artifacts = FakeArtifacts()
        self.audit = audit


class _Response:
    status_code = 202


class _Client:
    def __init__(self, calls: list[dict]) -> None:
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url, *, json=None, headers=None):
        self._calls.append({"url": url, "json": json, "headers": headers})
        return _Response()


def test_http_audit_sink_posts_task_scoped_events() -> None:
    calls: list[dict] = []

    async def _run() -> None:
        sink = HttpAuditSink(
            "http://runner:8002",
            lambda: "task-token",
            task_id="task-1",
            client_factory=lambda **_kwargs: _Client(calls),
        )
        await sink.append(
            {"action": "sandbox.code_run.started", "payload": {"command": "git"}}
        )

    asyncio.run(_run())
    assert calls[0]["url"] == "http://runner:8002/internal/v1/tasks/task-1/audit"
    assert calls[0]["headers"] == {"Authorization": "Bearer task-token"}
    assert calls[0]["json"]["action"] == "sandbox.code_run.started"
    assert calls[0]["json"]["ts"]


def test_http_audit_sink_serialises_engine_audit_entries() -> None:
    """The engine hands ``AuditEntry`` models (datetime ts), not plain dicts."""

    calls: list[dict] = []

    class Entry:
        def model_dump(self, *, mode: str):
            assert mode == "json"
            return {
                "action": "workflow.step.completed",
                "target": "task-1",
                "payload": {"step_id": "s1"},
                "ts": "2026-11-24T10:00:00+00:00",
            }

    async def _run() -> None:
        sink = HttpAuditSink(
            "http://runner:8002",
            lambda: "token",
            task_id="task-1",
            client_factory=lambda **_kwargs: _Client(calls),
        )
        await sink.append(Entry())

    asyncio.run(_run())
    assert calls[0]["json"]["action"] == "workflow.step.completed"
    assert calls[0]["json"]["ts"] == "2026-11-24T10:00:00+00:00"


def test_http_audit_sink_is_best_effort_without_a_token() -> None:
    calls: list[dict] = []

    async def _run() -> None:
        sink = HttpAuditSink(
            "http://runner:8002",
            lambda: None,
            task_id="task-1",
            client_factory=lambda **_kwargs: _Client(calls),
        )
        await sink.append({"action": "sandbox.code_run.started"})

    asyncio.run(_run())
    assert calls == []


def test_code_run_audits_started_and_completed_commands() -> None:
    sink = Sink()
    ctx = Ctx(audit=sink)
    step = StepDef(
        id="s1",
        type="code_run",
        inputs={"command": ["python3", "-c", "print('audit-ok')"]},
        outputs=["run.log"],
    )
    result = asyncio.run(CodeRunHandler().execute(step, ctx))
    assert result.status.value == "succeeded", result.error
    actions = [event["action"] for event in sink.events]
    assert actions == [
        "sandbox.code_run.started",
        "sandbox.code_run.completed",
    ]
    started = sink.events[0]["payload"]
    assert started["command"] == "python3"
    assert started["argv_count"] == 3
    completed = sink.events[1]["payload"]
    assert completed["exit"] == 0
    assert completed["status"] == "ok"
    assert completed["stdout_bytes"] > 0
    assert sink.events[0]["target"] == "task-1"


def test_code_run_audits_allowlist_rejections() -> None:
    sink = Sink()
    ctx = Ctx(audit=sink)
    step = StepDef(
        id="s1",
        type="code_run",
        inputs={"command": ["bash", "-c", "echo nope"]},
    )
    result = asyncio.run(CodeRunHandler().execute(step, ctx))
    assert result.status.value == "fatal"
    assert sink.events[0]["action"] == "sandbox.code_run.rejected"
    assert sink.events[0]["payload"]["command"] == "bash"


def test_workflow_host_injects_the_audit_sink_into_the_engine(
    monkeypatch,
) -> None:
    import tidal_runtime.workflow_host as host_module

    captured: dict = {}

    class SpyEngine:
        def __init__(self, *args, **kwargs) -> None:
            captured.update(kwargs)

        async def run(self, workflow, task, ctx):
            return "ran"

    monkeypatch.setattr(host_module, "WorkflowEngine", SpyEngine)
    workflow = WorkflowDef(
        id="WF-AUDIT",
        title="audit probe",
        task_type="doc",
        steps=[
            StepDef(
                id="s1",
                type="notify",
                inputs={"event": "task.succeeded"},
            )
        ],
    )
    host = WorkflowHost(
        registry=WorkflowRegistry({"WF-AUDIT": workflow}),
        handlers={},
        root=Path("."),
    )
    sink = Sink()
    ctx = SimpleNamespace(
        task=SimpleNamespace(
            id="task-1", tenant_id="t1", owner_uid="u1", params={}
        ),
        objects=SimpleNamespace(),
        current_step=0,
        checkpoint_step=0,
        latest_checkpoint_uri=None,
        should_drain=lambda: False,
        heartbeat=SimpleNamespace(timed_out=False),
        audit=sink,
        llm=None,
        mcp=None,
        artifacts=None,
        checkpoints=None,
        log=logging.getLogger("test"),
        record_usage=lambda *args, **kwargs: None,
    )
    asyncio.run(
        host.run(workflow, ctx.task, ctx, checkpoint_root_uri="s3://cp/task-1")
    )
    assert captured["audit"] is sink