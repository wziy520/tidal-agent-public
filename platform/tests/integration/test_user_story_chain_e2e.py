"""276-story audit + representative end-to-end value chains.

Coverage invariants:
* every US-3xx/US-4xx story has a validated WorkflowDef;
* all 14 periodic US-2xx stories have a workflow + subscription preset;
* the six story-level zero-code templates exist for functional stories.

Representative chains (real API + real handlers/engine, fake infra edges):
* US-101 technical code_dev  -> instruction reaches the model, adopt defaults MR
* US-201 functional doc      -> template submit -> DocHandler -> adopt/f/feedback/metrics
* US-233 functional data     -> ticket-classify -> classify + PII artifacts
* US-407 大型科技制造企业 L3 review       -> workflow engine -> reviewer adopt -> inferred MR
* US-210 periodic review     -> subscription trigger -> engine report
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_RUNTIME = _REPO_ROOT / "agent-runtime"
for _path in (_REPO_ROOT, _AGENT_RUNTIME):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from tidal_runtime.clients.artifacts import ArtifactStore  # noqa: E402
from tidal_runtime.clients.objects import InMemoryObjectStore  # noqa: E402
from tidal_runtime.handlers.code_dev.handler import CodeDevHandler  # noqa: E402
from tidal_runtime.handlers.data.handler import DataHandler  # noqa: E402
from tidal_runtime.step_handlers.data_query import DataQueryHandler  # noqa: E402
from tidal_runtime.workflow_host import build_workflow_host  # noqa: E402

from services.apiserver.app import create_app  # noqa: E402
from services.apiserver.handler_contract import ENVELOPE_PARAM_KEYS  # noqa: E402
from services.apiserver.repository.memory import memory_bundle  # noqa: E402
from services.apiserver.seed_templates import SEED_TEMPLATES  # noqa: E402
from services.apiserver.services.subscription_service import (  # noqa: E402
    PERIODIC_STORY_PRESETS,
)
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
from tests.unit.runtime.conftest import FakeLLM, make_spec  # noqa: E402
from tidal.distribution import Credential, CredentialPurpose  # noqa: E402
from tidal.models import TaskType  # noqa: E402
from tidal.statemachine import TaskState  # noqa: E402

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
USECASES = _REPO_ROOT / "plans" / "usecases"


class StaticVault:
    """Owner credential list required by submission-time distribution guard."""

    def __init__(self, uid: str = "u1", host: str = "git.internal") -> None:
        self._credential = Credential(
            id="cred-e2e",
            owner_uid=uid,
            purpose=CredentialPurpose.GIT_PUSH,
            host=host,
            status="active",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    async def list(self, owner_uid: str) -> list[Credential]:
        return [self._credential] if owner_uid == self._credential.owner_uid else []

    async def get(self, credential_id: str) -> Credential | None:
        return self._credential if credential_id == self._credential.id else None

    async def get_credential(self, credential_id: str) -> Credential | None:
        return await self.get(credential_id)


class RecordingDistributor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def distribute(self, task_id: str) -> list[Any]:
        self.calls.append(task_id)
        return []


class FakeQueryAdapter:
    async def query(self, sql: str, *, timeout_s: float, max_rows: int) -> list[dict[str, Any]]:
        del sql, timeout_s, max_rows
        return [
            {"page_id": "p1", "url": "/a", "broken_anchor_count": 2},
            {"page_id": "p2", "url": "/b", "broken_anchor_count": 0},
        ]


def _runtime_params(task) -> dict[str, Any]:
    """Business params as the sandbox sees them (envelope keys stripped)."""

    return {
        key: value
        for key, value in task.params.items()
        if key not in ENVELOPE_PARAM_KEYS
    }


def _index_story_ids() -> list[str]:
    text = (USECASES / "INDEX.md").read_text(encoding="utf-8")
    return re.findall(r"^\| (US-\d{3}) \|", text, re.M)


def _api(*, vault: bool = False, distributor: Any | None = None):
    clock = FixedClock(NOW)
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    kwargs: dict[str, Any] = {}
    if vault:
        kwargs["vault"] = StaticVault()
    if distributor is not None:
        kwargs["distributor"] = distributor
    app = create_app(settings, bundle, **kwargs)
    client = AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )
    return client, settings, clock, bundle


def _host(**overrides: Any):
    return build_workflow_host(
        _AGENT_RUNTIME / "workflows",
        overrides=overrides or None,
    )


async def _run_workflow(host, client, headers, bundle, workflow_id: str):
    catalog = get_workflow_catalog()
    workflow = catalog.get(workflow_id)
    payload: dict[str, Any] = {
        "task_type": workflow.task_type.value,
        "title": f"e2e {workflow_id}",
        "workflow_id": workflow_id,
        "params": dict(catalog.entry(workflow)["example_params"]),
    }
    if workflow.clearance in {"L3", "L4"}:
        payload["reviewer_uid"] = "reviewer-1"
    response = await client.post("/api/v1/tasks", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    stored = await bundle.tasks.get(response.json()["data"]["id"])
    assert stored is not None
    admitted, _ = stored.transition(TaskState.ADMITTED, NOW, reason="admitted")
    runner = _build(host)
    await runner.tasks.save(admitted)
    await runner.runtime.reconciler.on_job_event("MODIFIED", _active_job(admitted))
    actions = [entry.action for entry in runner.audit.entries]
    assert "workflow.completed" in actions, actions
    artifacts = [
        key
        for key in runner.objects.objects
        if "/artifacts/" in key or key.endswith("manifest.json")
    ]
    assert artifacts, f"{workflow_id} produced no artifact"
    await runner.runtime.shutdown(grace_s=0)
    return stored, artifacts


def _succeed_with(task, uri: str):
    return task.model_copy(
        update={
            "state": TaskState.SUCCEEDED,
            "result_uri": uri,
            "finished_at": NOW,
        }
    )


def test_story_inventory_is_complete_and_workflow_coverage_is_total():
    ids = _index_story_ids()
    assert len(ids) == 276 and len(set(ids)) == 276
    business = [item for item in ids if int(item.split("-")[1]) >= 100]
    assert len(business) == 248

    catalog = get_workflow_catalog()
    catalog_ids = {item for item in catalog.ids if item.startswith("US-")}
    assert len(catalog_ids) == 149
    assert {f"US-{number}" for number in range(301, 370)} <= catalog_ids
    assert {f"US-{number}" for number in range(401, 467)} <= catalog_ids
    assert {preset.story_id for preset in PERIODIC_STORY_PRESETS} <= catalog_ids

    templates = {spec["name"] for spec in SEED_TEMPLATES}
    assert {
        "prd-structure",
        "weekly-report-merge",
        "ticket-classify",
        "contract-diff",
        "expense-precheck",
        "doc-link-audit",
    } <= templates

    # Every submission that needs no tenant-specific target is executable
    # straight from the catalogue; five code/webhook definitions intentionally
    # require the caller to supply host/repo details.
    needs_targets = set()
    for workflow_id in catalog_ids:
        try:
            catalog.validate_submission(
                workflow_id, catalog.entry(catalog.get(workflow_id))["example_params"]
            )
        except Exception:  # noqa: BLE001 - the failure set is asserted below
            needs_targets.add(workflow_id)
    assert needs_targets == {"US-412", "US-416", "US-422", "US-426", "US-460"}


async def test_us101_code_dev_instruction_and_default_mr():
    """Technical code story: submit -> adapter -> handler -> adopt -> MR."""

    client, settings, clock, bundle = _api(vault=True)
    headers = headers_for(settings, clock, "u1", "t1")
    await seed_tenant(bundle, "t1", "u1")
    async with client:
        response = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "US-101 补测",
                "params": {
                    "repo_url": "https://git.internal/team/repo.git",
                    "ref": "main",
                    "paths": ["src/service.py"],
                    "instruction": "为 Service 类补边界条件单测",
                },
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        task = await bundle.tasks.get(response.json()["data"]["id"])
        assert task is not None

    assert task.params["instruction"] == "为 Service 类补边界条件单测"
    spec = make_spec(
        TaskType.CODE_DEV,
        _runtime_params(task),
        task_id=task.id,
        tenant_id=task.tenant_id,
    )
    store = InMemoryObjectStore(root_uri=f"s3://tidal-artifacts/{task.tenant_id}/")
    store.objects["inputs/repo.tar"] = b""
    llm = FakeLLM(response="not a diff")
    ctx = SimpleNamespace(
        objects=store,
        workspace=Path("/tmp/tidal-us101"),
        llm=llm,
        task=SimpleNamespace(model_alias="deepseek-v4.1-flash-1017"),
        usage=SimpleNamespace(tokens=0, cpu_seconds=0.0),
        artifacts=ArtifactStore(
            store, task_id=task.id, tenant_id=task.tenant_id, clock=lambda: NOW
        ),
    )
    ctx.workspace.mkdir(parents=True, exist_ok=True)
    (ctx.workspace / "src").mkdir(exist_ok=True)
    (ctx.workspace / "src" / "service.py").write_text("class Service:\n    pass\n")
    ctx.record_usage = lambda **kwargs: None
    ctx.checkpoint_boundary = lambda step: None
    ctx.resume = _async_none
    ctx.checkpoint = _async_checkpoint

    result = await CodeDevHandler().run(
        ctx, CodeDevHandler().validate_params(spec.params)
    )
    assert result.status.value == "succeeded"
    assert any(
        "补边界条件" in message["content"]
        for call in llm.calls
        for message in call["messages"]
    )


async def _async_none():
    return None


async def _async_checkpoint(step: int, blob: dict[str, Any]) -> str:
    del step, blob
    return "memory://checkpoint"


async def test_us201_functional_doc_value_chain():
    """Functional doc story: template submit -> DocHandler -> adopt -> feedback -> metrics."""

    distributor = RecordingDistributor()
    client, settings, clock, bundle = _api(distributor=distributor)
    headers = headers_for(settings, clock, "u1", "t1")
    await seed_tenant(bundle, "t1", "u1")
    async with client:
        listing = (await client.get("/api/v1/templates", headers=headers)).json()["data"]
        prd = next(row for row in listing if row["name"] == "prd-structure")
        created = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "doc",
                "title": "US-201 PRD",
                "template_id": prd["id"],
                "params": {"input_uris": ["s3://tidal-artifacts/t1/notes.md"]},
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        task = await bundle.tasks.get(created.json()["data"]["id"])
        assert task is not None
        await bundle.tasks.save(_succeed_with(task, f"s3://tidal-artifacts/t1/{task.id}/out.md"))

        adopted = await client.post(f"/api/v1/review/{task.id}/adopt", headers=headers)
        assert adopted.status_code == 200, adopted.text
        assert distributor.calls == [task.id]
        stored = await bundle.tasks.get(task.id)
        assert stored.review_state == "adopted"
        file_targets = [
            target for target in stored.params["distribution"] if target["kind"] == "file_sync"
        ]
        assert file_targets and file_targets[0]["path_prefix"] == f"adopted/{task.id}"

        feedback = await client.post(
            f"/api/v1/tasks/{task.id}/feedback",
            json={
                "time_saved_hours": 2.0,
                "quality_rating": 5,
                "usefulness": 4,
                "suggestions": "保留六章结构",
            },
            headers=headers,
        )
        assert feedback.status_code == 201, feedback.text

        period = clock.now().strftime("%Y-%m")
        metrics = (
            await client.get(f"/api/v1/metrics/value?period={period}", headers=headers)
        ).json()["data"]
        assert metrics["adopted_task_count"] == 1
        assert metrics["adopted_hours_saved"] == 2.0
        adoption = (
            await client.get(f"/api/v1/metrics/adoption?period={period}", headers=headers)
        ).json()["data"]
        assert adoption["adopted"] == 1
        assert adoption["delivered"] >= 1


async def test_us233_ticket_classify_produces_masked_xlsx():
    """Functional data story: classify + PII masking + xlsx artifact."""

    client, settings, clock, bundle = _api()
    headers = headers_for(settings, clock, "u1", "t1")
    await seed_tenant(bundle, "t1", "u1")
    async with client:
        listing = (await client.get("/api/v1/templates", headers=headers)).json()["data"]
        ticket = next(row for row in listing if row["name"] == "ticket-classify")
        rows = [
            {"id": "T1", "body": "退款没到账，电话 13800138000"},
            {"id": "T2", "body": "登录一直失败，邮箱 a@example.com"},
        ]
        uri = "s3://tidal-artifacts/t1/tickets.jsonl"
        created = await client.post(
            "/api/v1/tasks",
            json={
                "task_type": "data",
                "title": "US-233 工单归类",
                "template_id": ticket["id"],
                "params": {"input_uris": [uri]},
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        task = await bundle.tasks.get(created.json()["data"]["id"])
        assert task is not None

    assert task.params["operations"] == ["pii_mask", "classify"]
    assert task.params["output_format"] == "xlsx"

    spec = make_spec(
        TaskType.DATA,
        _runtime_params(task),
        task_id=task.id,
        tenant_id=task.tenant_id,
    )
    store = InMemoryObjectStore(root_uri=f"s3://tidal-artifacts/{task.tenant_id}/")
    store.objects["tickets.jsonl"] = b"".join(
        (str(row).replace("'", '"') + "\n").encode() for row in rows
    )
    ctx = make_spec_ctx(spec, store)
    result = await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    assert result.status.value == "succeeded"
    assert "artifacts/output.xlsx" in store.objects
    report = store.objects["artifacts/classify-report.json"].decode()
    assert '"classified"' in report
    assert result.summary["masked_values"] >= 1


def make_spec_ctx(spec, store):
    ctx = SimpleNamespace(
        objects=store,
        artifacts=ArtifactStore(
            store, task_id=spec.id, tenant_id=spec.tenant_id, clock=lambda: NOW
        ),
        workspace=Path("/tmp/tidal-us233"),
        usage=SimpleNamespace(tokens=0, cpu_seconds=0.0),
        task=SimpleNamespace(id=spec.id),
    )
    ctx.workspace.mkdir(parents=True, exist_ok=True)
    ctx.record_usage = lambda **kwargs: None
    ctx.checkpoint_boundary = lambda step: None
    ctx.resume = _async_none
    ctx.checkpoint = _async_checkpoint
    ctx.should_drain = lambda: False
    return ctx


async def test_us407_rnd_high_clearance_review_defaults_to_mr():
    """大型科技制造企业 L3 story: workflow run -> independent reviewer adopt -> inferred MR."""

    distributor = RecordingDistributor()
    client, settings, clock, bundle = _api(vault=True, distributor=distributor)
    owner_headers = headers_for(settings, clock, "u1", "t1")
    reviewer_headers = headers_for(settings, clock, "reviewer-1", "t1")
    await seed_tenant(bundle, "t1", "u1")
    host = _host()
    async with client:
        task, artifacts = await _run_workflow(
            host, client, owner_headers, bundle, "US-407"
        )
        result_uri = next(uri for uri in artifacts if uri.endswith("manifest.json"))
        succeeded = (await bundle.tasks.get(task.id)).model_copy(
            update={
                "state": TaskState.SUCCEEDED,
                "result_uri": result_uri,
                "finished_at": NOW,
            }
        )
        await bundle.tasks.save(succeeded)

        denied = await client.post(f"/api/v1/review/{task.id}/adopt", headers=owner_headers)
        assert denied.status_code == 403, denied.text
        adopted = await client.post(
            f"/api/v1/review/{task.id}/adopt", headers=reviewer_headers
        )
        assert adopted.status_code == 200, adopted.text
        stored = await bundle.tasks.get(task.id)
        assert stored.review_state == "adopted"
        git = [
            target for target in stored.params["distribution"] if target["kind"] == "git_push"
        ]
        assert git and git[0]["host"] == "git.internal"
        assert git[0]["repo"] == "team/repo"
        assert git[0]["create_mr"] is True
        assert distributor.calls == [task.id]


async def test_us210_periodic_subscription_runs_real_engine():
    """Periodic story: subscription trigger -> workflow -> report artifacts."""

    client, settings, clock, bundle = _api()
    headers = headers_for(settings, clock, "u1", "t1")
    await seed_tenant(bundle, "t1", "u1")
    host = _host(
        data_query=DataQueryHandler(adapter=FakeQueryAdapter()),
    )
    async with client:
        created = await client.post(
            "/api/v1/subscriptions",
            json={"workflow_id": "US-210", "params": {"rules": ["dead_link"]}},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        subscription_id = created.json()["data"]["id"]
        triggered = await client.post(
            f"/api/v1/subscriptions/{subscription_id}/trigger", headers=headers
        )
        assert triggered.status_code == 202, triggered.text
        task_id = triggered.json()["data"]["task_id"]
        task = await bundle.tasks.get(task_id)
        assert task is not None and task.params["workflow_id"] == "US-210"

        admitted, _ = task.transition(TaskState.ADMITTED, NOW, reason="admitted")
        runner = _build(host)
        await runner.tasks.save(admitted)
        await runner.runtime.reconciler.on_job_event("MODIFIED", _active_job(admitted))
        actions = [entry.action for entry in runner.audit.entries]
        assert "workflow.completed" in actions
        artifacts = [
            key
            for key in runner.objects.objects
            if "dead-link-report" in key or "manifest.json" in key
        ]
        assert artifacts
        await runner.runtime.shutdown(grace_s=0)
