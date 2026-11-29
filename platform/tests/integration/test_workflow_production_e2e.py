"""Production e2e: ADMITTED task -> WorkflowDef -> real engine -> DAG done.

The composition root is the real :func:`build_production_runtime` with the real
``WorkflowRegistry`` (135 definitions), the real shared step library and the
real 大型科技制造企业 domain handlers.  Only infrastructure edges are in-memory fakes.
This is the runner-side half of spec 13 section 7; the sandbox runtime half is
covered by ``agent-runtime/tests/test_workflow_host.py``.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_RUNTIME = _REPO_ROOT / "agent-runtime"
if str(_AGENT_RUNTIME) not in sys.path:
    sys.path.insert(0, str(_AGENT_RUNTIME))

from domain_handlers.rnd import fake_params_for  # noqa: E402
from tidal_runtime.clients.artifacts import ArtifactStore  # noqa: E402
from tidal_runtime.workflow_host import (  # noqa: E402
    WorkflowHost,
    build_workflow_host,
)

from services.runner.sandbox import classify_trust  # noqa: E402
from services.runner.workflow_engine import WorkflowContext  # noqa: E402
from services.runner.workflow_host import (  # noqa: E402
    ProductionWorkflowCatalog,
    load_runner_workflow_host,
)
from services.wiring.production import build_production_runtime  # noqa: E402
from tests.conftest import make_task  # noqa: E402
from tests.unit.runner.conftest import (  # noqa: E402
    FIXED_NOW,
    TASK_ID,
    FakeK8sGateway,
    job_active,
)
from tests.unit.runner_assembly.conftest import (  # noqa: E402
    FakeMetaRepo,
    FakePresigner,
    FakeRedis,
    FakeTaskRepo,
    RecordingSink,
    make_settings,
    make_tidal,
)
from tidal.models import TaskType  # noqa: E402
from tidal.statemachine import TaskState  # noqa: E402
from tidal.workflow import WorkflowDef  # noqa: E402

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# infrastructure fakes (edges only)
# ---------------------------------------------------------------------------


class FakeObjectStore:
    """Task-scoped object storage + checkpoint writer for the engine."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, key: str, data: bytes) -> str:
        uri = f"s3://tidal-artifacts/{key}"
        self.objects[uri] = data
        return uri

    async def put_artifact(
        self, tenant_id: str, task_id: str, name: str, blob: bytes
    ) -> str:
        return await self.put(
            f"{tenant_id}/{task_id}/checkpoints/workflow/{name}", blob
        )

    async def get(self, uri: str) -> bytes:
        return self.objects[uri]

    async def get_uri(self, uri: str) -> bytes:
        return self.objects[uri]

    async def get_bytes(self, uri: str) -> bytes:
        return self.objects[uri]


class FakeMCP:
    async def call(
        self, server: str, tool: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        del server, tool, arguments
        return {"items": [{"id": "w1", "sha256": "a" * 64}]}


class FakeLLM:
    async def chat(self, messages, model, **kwargs) -> Any:
        del messages, model, kwargs
        return SimpleNamespace(
            content="narrative", usage=SimpleNamespace(total_tokens=3)
        )


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.calls.append((uid, event, dict(payload)))


class RecordingAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    async def append(self, entry: Any) -> None:
        self.entries.append(entry)


class Bundle:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.tasks = runtime.repositories["tasks"]
        self.audit = runtime.repositories["audit"]
        self.objects = runtime.repositories["reader"]


def _build(
    host: WorkflowHost, *, with_context: bool = True
) -> Bundle:
    gateway = FakeK8sGateway()
    store = FakeObjectStore()
    audit = RecordingAudit()
    notifier = FakeNotifier()
    repositories = {
        "gateway": gateway,
        "redis": FakeRedis(),
        "presigner": FakePresigner(),
        "reader": store,
        "sink": RecordingSink(),
        "tasks": FakeTaskRepo(),
        "meta": FakeMetaRepo(),
        "audit": audit,
    }

    def context_factory(task: Any) -> WorkflowContext:
        return WorkflowContext(
            task=task,
            params=dict(task.params),
            llm=FakeLLM(),
            mcp=FakeMCP(),
            artifacts=ArtifactStore(
                store, task_id=task.id, tenant_id=task.tenant_id
            ),
            objects=store,
            notifier=notifier,
            drain_check=lambda: False,
        )

    runtime = build_production_runtime(
        make_settings(),
        tidal=make_tidal(),
        repositories=repositories,
        gateway=gateway,
        redis=repositories["redis"],
        presigner=repositories["presigner"],
        artifact_reader=store,
        event_sink=repositories["sink"],
        clock=lambda: FIXED_NOW,
        workflow_catalog=ProductionWorkflowCatalog(host.registry),
        workflow_handlers=host.handlers,
        workflow_context_factory=context_factory if with_context else None,
    )
    return Bundle(runtime)


def _sample_schema_value(spec: dict[str, Any]) -> Any:
    if "default" in spec:
        return spec["default"]
    kind = spec.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), "string")
    if kind == "array":
        return [_sample_schema_value(spec.get("items", {"type": "string"}))]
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


def _admitted(workflow: WorkflowDef) -> Any:
    return make_task(
        id=TASK_ID,
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=workflow.task_type,
        state=TaskState.ADMITTED,
        params={**sample_params(workflow), "workflow_id": workflow.id},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


def _active_job(task: Any) -> dict[str, Any]:
    job = job_active()
    job["metadata"]["labels"]["tidal.io/task-id"] = task.id
    return job


@pytest.fixture(scope="module")
def host() -> WorkflowHost:
    return build_workflow_host(_AGENT_RUNTIME / "workflows")


@pytest.mark.parametrize("workflow_id", ["US-301", "US-401"])
async def test_admitted_task_runs_real_engine_in_production_wiring(
    host: WorkflowHost, workflow_id: str
) -> None:
    bundle = _build(host)
    workflow = host.registry.get(workflow_id)
    task = _admitted(workflow)
    await bundle.tasks.save(task)

    outcome = await bundle.runtime.reconciler.on_job_event(
        "MODIFIED", _active_job(task)
    )

    assert outcome is not None
    assert outcome.task.state is TaskState.RUNNING
    actions = [entry.action for entry in bundle.audit.entries]
    assert "workflow.started" in actions
    assert "workflow.completed" in actions
    completed = next(
        entry for entry in bundle.audit.entries if entry.action == "workflow.completed"
    )
    assert completed.payload["workflow_id"] == workflow_id
    assert completed.target == task.id
    # Every DAG node completed (the engine only reaches completed when all do).
    assert (
        sum(1 for action in actions if action == "workflow.step.completed")
        == len(workflow.steps)
    )
    # Step checkpoints landed under the task prefix for exit-75 resume.
    assert any(
        "/checkpoints/workflow/checkpoint-" in uri for uri in bundle.objects.objects
    )
    assert bundle.runtime.services.workflow_runner is not None
    assert bundle.runtime.services.workflow_engine is not None
    await bundle.runtime.shutdown(grace_s=0)


async def test_legacy_task_is_not_routed_to_workflow_engine(
    host: WorkflowHost,
) -> None:
    bundle = _build(host)
    task = make_task(
        id=TASK_ID,
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_DEV,
        state=TaskState.ADMITTED,
        params={"prompt": "upgrade the dependency"},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    await bundle.tasks.save(task)

    outcome = await bundle.runtime.reconciler.on_job_event(
        "MODIFIED", _active_job(task)
    )

    assert outcome is not None and outcome.task.state is TaskState.RUNNING
    assert not any(
        entry.action.startswith("workflow.") for entry in bundle.audit.entries
    )
    # Catalogue + handlers are still assembled for routing/trust decisions.
    assert bundle.runtime.services.workflow_catalog is not None
    await bundle.runtime.shutdown(grace_s=0)


async def test_admitted_workflow_is_delegated_to_the_sandbox(
    host: WorkflowHost,
) -> None:
    # Production default: no in-process runner, but the runner resolves the
    # definition at ADMITTED and delegates execution to the Job.
    bundle = _build(host, with_context=False)
    assert bundle.runtime.services.workflow_runner is None
    workflow = host.registry.get("US-301")
    task = _admitted(workflow)
    await bundle.tasks.save(task)

    outcome = await bundle.runtime.reconciler.on_job_event(
        "MODIFIED", _active_job(task)
    )

    assert outcome is not None and outcome.task.state is TaskState.RUNNING
    assert bundle.runtime.services.workflow_catalog is not None
    assert bundle.runtime.services.workflow_engine is not None
    await bundle.runtime.shutdown(grace_s=0)


def test_runner_loads_catalogue_for_trust_classification(
    host: WorkflowHost,
) -> None:
    catalog = ProductionWorkflowCatalog(host.registry)
    review_workflow = host.registry.get("US-407")
    assert any(step.type.value == "code_run" for step in review_workflow.steps)

    review_task = make_task(
        id=TASK_ID,
        task_type=TaskType.REVIEW,
        params={"workflow_id": "US-407"},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    assert catalog.find(review_task) is review_workflow
    assert (
        classify_trust(
            review_task.task_type,
            review_task.params,
            workflow=catalog.find(review_task),
        )
        == "untrusted"
    )
    # Fail closed when the runner has no catalogue to classify a named workflow.
    assert (
        classify_trust(
            review_task.task_type,
            review_task.params,
            workflow=None,
            workflow_unresolved=True,
        )
        == "untrusted"
    )


def test_runner_host_loader_is_available_in_source_checkout() -> None:
    loaded = load_runner_workflow_host(make_settings())
    assert loaded is not None
    # 135 大型科技制造企业 story workflows + the shared code-review wedge template.
    assert len(loaded.catalog) == 150


def test_catalog_keeps_legacy_tasks_workflow_less(host: WorkflowHost) -> None:
    catalog = ProductionWorkflowCatalog(host.registry)
    legacy = make_task(
        id=TASK_ID,
        task_type=TaskType.CODE_EVAL,
        params={"prompt": "hi"},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    assert catalog.find(legacy) is None
    # The legacy doc handler's ``template`` key is not a workflow id.
    doc = make_task(
        id=TASK_ID,
        task_type=TaskType.DOC,
        params={"template": "prd", "sources": []},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )
    assert catalog.find(doc) is None