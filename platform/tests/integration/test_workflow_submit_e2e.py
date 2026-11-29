"""Submit → execute → artifact for representative R&D / 职能 / 大型科技制造企业 / 大型科技制造企业 stories.

The API server is assembled with the real services (memory repositories) and
the sandbox side uses the real workflow host: catalogue, shared DAG engine,
shared step library and 大型科技制造企业 domain handlers.  Only infrastructure edges
(MCP/LLM/object storage) are in-memory fakes.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_RUNTIME = _REPO_ROOT / "agent-runtime"
for _path in (_REPO_ROOT, _AGENT_RUNTIME):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from tidal_runtime.clients.artifacts import ArtifactStore  # noqa: E402
from tidal_runtime.clients.objects import InMemoryObjectStore  # noqa: E402
from tidal_runtime.handlers.doc.handler import DocHandler  # noqa: E402
from tidal_runtime.main import execute_handler  # noqa: E402
from tidal_runtime.task import TaskSpec  # noqa: E402
from tidal_runtime.workflow_host import build_workflow_host  # noqa: E402

from services.apiserver.app import create_app  # noqa: E402
from services.apiserver.repository.memory import memory_bundle  # noqa: E402
from services.apiserver.template_support import get_workflow_catalog  # noqa: E402
from tests.integration.test_workflow_production_e2e import (  # noqa: E402
    _active_job,
    _build,
)
from tests.unit.apiserver.conftest import (  # noqa: E402
    FixedClock,
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.models import TaskType  # noqa: E402
from tidal.statemachine import TaskState  # noqa: E402

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)


class _FakeLLM:
    async def chat(self, messages, model, **kwargs):  # noqa: ANN001
        del messages, model, kwargs
        return SimpleNamespace(
            content="# generated\n\n- item one\n- item two\n",
            usage=SimpleNamespace(total_tokens=3),
        )


class _LegacyContext:
    """TaskContext surface required by the legacy DocHandler."""

    def __init__(self, spec: TaskSpec, *, source_uri: str, text: bytes) -> None:
        root = f"s3://tidal-artifacts/{spec.tenant_id}/"
        self.objects = InMemoryObjectStore(root)
        self.objects.objects["notes.md"] = text
        self.artifacts = ArtifactStore(
            self.objects, task_id=spec.id, tenant_id=spec.tenant_id
        )
        self.llm = _FakeLLM()
        self.usage = SimpleNamespace(tokens=0, cpu_seconds=0.0)
        self.task = SimpleNamespace(
            id=spec.id,
            tenant_id=spec.tenant_id,
            owner_uid=spec.owner_uid,
            task_type=spec.task_type,
            params=dict(spec.params),
            model_alias=spec.model_alias,
        )
        self.current_step = 0
        self.source_uri = source_uri

    async def resume(self):
        return None

    def checkpoint_boundary(self, step: int) -> None:
        self.current_step = step

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        self.current_step = step
        return "memory://checkpoint"

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage.tokens += tokens
        self.usage.cpu_seconds += cpu_seconds

    def should_drain(self) -> bool:
        return False


@pytest.fixture(scope="module")
def host():
    return build_workflow_host(_AGENT_RUNTIME / "workflows")


async def _api():
    clock = FixedClock()
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "u1")
    app = create_app(settings, bundle)
    client = AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )
    headers = headers_for(settings, clock, "u1", "t1")
    return client, headers, bundle


def _workflow_payload(workflow_id: str, **overrides: Any) -> dict[str, Any]:
    catalog = get_workflow_catalog()
    workflow = catalog.get(workflow_id)
    payload: dict[str, Any] = {
        "task_type": workflow.task_type.value,
        "title": f"e2e {workflow_id}",
        "workflow_id": workflow_id,
        "params": dict(catalog.entry(workflow)["example_params"]),
    }
    payload.update(overrides)
    return payload


async def _run_workflow(host, client, headers, bundle, workflow_id: str) -> Any:
    payload = _workflow_payload(
        workflow_id,
        reviewer_uid="reviewer-1"
        if get_workflow_catalog().get(workflow_id).clearance in {"L3", "L4"}
        else None,
    )
    if payload.get("reviewer_uid") is None:
        payload.pop("reviewer_uid", None)
    response = await client.post("/api/v1/tasks", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    stored = await bundle.tasks.get(response.json()["data"]["id"])
    assert stored is not None
    admitted, _event = stored.transition(
        TaskState.ADMITTED, NOW, reason="admitted"
    )
    runner = _build(host)
    await runner.tasks.save(admitted)
    outcome = await runner.runtime.reconciler.on_job_event(
        "MODIFIED", _active_job(admitted)
    )
    assert outcome is not None and outcome.task.state is TaskState.RUNNING
    actions = [entry.action for entry in runner.audit.entries]
    assert "workflow.started" in actions
    assert "workflow.completed" in actions
    workflow = get_workflow_catalog().get(workflow_id)
    assert (
        sum(1 for action in actions if action == "workflow.step.completed")
        == len(workflow.steps)
    )
    artifacts = [
        key
        for key in runner.objects.objects
        if "/artifacts/" in key or key.endswith("manifest.json")
    ]
    assert artifacts, f"{workflow_id} produced no artifact"
    await runner.runtime.shutdown(grace_s=0)
    return artifacts


async def test_mfg_story_submit_execute_and_artifact(host):
    client, headers, bundle = await _api()
    async with client:
        artifacts = await _run_workflow(host, client, headers, bundle, "US-333")
    assert any("plan-scenarios" in key for key in artifacts)


async def test_mfg_rnd_story_submit_execute_and_artifact(host):
    client, headers, bundle = await _api()
    async with client:
        artifacts = await _run_workflow(host, client, headers, bundle, "US-301")
    assert artifacts


@pytest.mark.parametrize("workflow_id", ["US-401", "US-405"])
async def test_rnd_and_rnd_story_submit_execute_and_artifact(host, workflow_id):
    client, headers, bundle = await _api()
    async with client:
        artifacts = await _run_workflow(host, client, headers, bundle, workflow_id)
    assert artifacts


async def test_functional_story_template_submit_execute_and_artifact():
    """职能类 US-201-ish: prd-structure template → real DocHandler artifacts."""

    client, headers, bundle = await _api()
    async with client:
        listing = (
            await client.get("/api/v1/templates", headers=headers)
        ).json()["data"]
        prd = next(row for row in listing if row["name"] == "prd-structure")
        response = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "doc",
                "title": "e2e prd",
                "template_id": prd["id"],
                "params": {
                    "input_uris": ["s3://tidal-artifacts/t1/notes.md"]
                },
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        stored = await bundle.tasks.get(response.json()["data"]["id"])
    assert stored is not None
    spec = TaskSpec(
        id=stored.id,
        tenant_id=stored.tenant_id,
        owner_uid=stored.owner_uid,
        task_type=stored.task_type,
        params=dict(stored.params),
        est_duration_s=stored.est_duration_s,
        active_deadline_s=stored.est_duration_s * 2,
    )
    ctx = _LegacyContext(
        spec,
        source_uri="s3://tidal-artifacts/t1/notes.md",
        text=b"# Notes\n\nThe billing module must retry idempotently.\n",
    )
    code = await execute_handler(spec, DocHandler(), ctx)
    assert code == 0
    assert ctx.artifacts.files
    assert any(ref.name.endswith(".md") for ref in ctx.artifacts.files)
    manifest = ctx.objects.objects.get("artifacts/manifest.json")
    assert manifest and b'"task_id"' in manifest


def test_workflow_catalog_covers_all_135_story_definitions():
    catalog = get_workflow_catalog()
    story_ids = {item for item in catalog.ids if item.startswith("US-")}
    assert len(story_ids) == 149
    assert len(catalog) == 150  # + shared code-review wedge
    assert TaskType.DOC in {item.task_type for item in catalog.list()}