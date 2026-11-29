"""Regression tests for the workflow/registry/handler audit (P0-P3).

These tests encode the executable-workflow contract: every definition loads,
every declared context ref is fetchable via the shared MCP client, every
declared output is produced, approval gates carry named approvers and persist
approvals, and platform-controlled clearance/distribution keys cannot be
downgraded by task params.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from services.runner.workflow_engine import WorkflowContext, WorkflowEngine
from tidal.errors import ValidationError
from tidal.models import TaskType
from tidal.workflow import StepDef, StepStatus, WorkflowDef

from domain_handlers.mfg import HANDLER_NAMES as MFG_HANDLER_NAMES
from domain_handlers.rnd import build_handlers as rnd_handlers
from domain_handlers.rnd import fake_params_for as rnd_fake_params
from tidal_runtime.step_handlers import (
    InMemoryApprovalStore,
    NotifyHandler,
    build_handlers,
)
from tidal_runtime.step_handlers.approval_gate import (
    ApprovalGateHandler,
    sign_approval_token,
    verify_approval_token,
)
from tidal_runtime.step_handlers.approval_store import ApprovalService, FileApprovalStore
from tidal_runtime.step_handlers.artifact_collect import ArtifactCollectHandler
from tidal_runtime.step_handlers.base import context_value, resolve_templates
from tidal_runtime.step_handlers.code_run import CodeRunHandler
from tidal_runtime.step_handlers.data_query import DataQueryHandler
from tidal_runtime.step_handlers.doc_transform import DocTransformHandler
from tidal_runtime.step_handlers.fetch_context import FetchContextHandler, parse_mcp_ref
from tidal_runtime.step_handlers.git_clone import GitCloneHandler
from tidal_runtime.task import TaskSpec, TaskView
from tidal_runtime.workflow_registry import WorkflowRegistry, WorkflowRegistryError

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)
WORKFLOW_ROOT = Path(__file__).resolve().parents[1] / "workflows"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeMCP:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result if result is not None else {"items": [1, 2]}
        self.error = error
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None):
        self.calls.append((server, tool, dict(arguments or {})))
        if self.error is not None:
            raise self.error
        return self.result


class FakeLLM:
    async def chat(self, messages, model, **kwargs):
        return SimpleNamespace(
            content="narrative",
            usage=SimpleNamespace(total_tokens=3),
        )


class FakeArtifacts:
    def __init__(self) -> None:
        self.files: list[Any] = []
        self.puts: list[tuple[str, bytes]] = []
        self.manifests: list[tuple[str, dict[str, Any]]] = []
        self.manifest_uri = "s3://artifacts/manifest.json"

    async def put(self, name: str, data: bytes) -> str:
        self.puts.append((name, data))
        uri = f"memory://artifacts/{name}"
        self.files.append(
            SimpleNamespace(name=name, uri=uri, size=len(data), sha256="0" * 64)
        )
        return uri

    def ref(self, name: str):
        for item in self.files:
            if item.name == name:
                return item
        return None

    async def write_manifest(self, handler: str, manifest: Any = None) -> str:
        self.manifests.append((handler, dict(manifest or {})))
        return self.manifest_uri


class FakeObjects:
    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.blobs = blobs or {}
        self.puts: list[tuple[str, bytes]] = []

    async def get_uri(self, uri: str) -> bytes:
        return self.blobs[uri]

    async def get(self, key: str) -> bytes:
        return self.blobs[key]

    async def put(self, key: str, data: bytes) -> str:
        self.puts.append((key, data))
        return f"s3://artifacts/{key}"


class FakeNotify:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.events.append((uid, event, payload))


class FakeCtx:
    def __init__(self, **overrides: Any) -> None:
        self.task = SimpleNamespace(
            id="task-1",
            tenant_id="tenant-1",
            owner_uid="u-1",
            clearance="L3",
            params={},
            model_alias="deepseek-v4.1-flash-1017",
        )
        self.llm = FakeLLM()
        self.mcp = FakeMCP()
        self.artifacts = FakeArtifacts()
        self.objects = FakeObjects()
        self.checkpoints = None
        self.log = logging.getLogger("test.contract")
        self.params: dict[str, Any] = {}
        self.resolved_context: dict[str, Any] = {}
        self.step_outputs: dict[str, Any] = {}
        self.usage: list[tuple[int, float]] = []
        self.notifier = None
        self.workspace = None
        for key, value in overrides.items():
            setattr(self, key, value)

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage.append((tokens, cpu_seconds))


def make_step(uses: str, **inputs: Any) -> StepDef:
    return StepDef(id="s1", type="domain", uses=uses, inputs=inputs)


def _sample_schema_value(spec: dict[str, Any]) -> Any:
    if "default" in spec:
        return spec["default"]
    if spec.get("enum"):
        return spec["enum"][0]
    kind = spec.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), "string")
    if kind == "array":
        item_spec = spec.get("items", {"type": "string"})
        count = max(int(spec.get("minItems", 1)), 1)
        if item_spec.get("enum"):
            item_spec = {**item_spec, "type": item_spec.get("type", "string")}
        item = _sample_schema_value(item_spec)
        return [item for _ in range(count)]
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
    fmt = spec.get("format")
    if fmt == "uri":
        return "s3://tidal-artifacts/sample/input.json"
    if fmt == "date-time":
        return "2026-11-20T21:00:00+08:00"
    return "sample"


def sample_params_for(workflow: WorkflowDef) -> dict[str, Any]:
    schema = workflow.params_schema or {}
    if isinstance(schema.get("properties"), dict):
        params = {
            name: _sample_schema_value(spec)
            for name, spec in schema["properties"].items()
        }
        params["project_space"] = "proj-demo"
        if "domain_cell" in schema["properties"] or "domain_cell" in schema.get("required", []):
            enum = schema["properties"].get("domain_cell", {}).get("enum")
            if enum:
                params["domain_cell"] = enum[0]
        return params
    return rnd_fake_params(workflow)


@pytest.fixture(scope="module")
def registry() -> WorkflowRegistry:
    handlers = set(MFG_HANDLER_NAMES) | set(rnd_handlers())
    return WorkflowRegistry.load(domain_handlers=handlers)


# ---------------------------------------------------------------------------
# 135 definitions / load-time validation
# ---------------------------------------------------------------------------


def test_registry_loads_all_135_and_forces_explicit_dependencies(
    registry: WorkflowRegistry,
) -> None:
    assert len(registry) == 150
    for workflow_id in registry.ids:
        workflow = registry.get(workflow_id)
        for step in workflow.steps[1:]:
            assert step.depends_on, f"{workflow_id}/{step.id} must be explicit"
        assert len(set(step.id for step in workflow.steps)) == len(workflow.steps)


def test_every_workflow_context_ref_is_executable(registry: WorkflowRegistry) -> None:
    """Every one of the 144 mcp://server/path refs must pass validation."""

    async def _run() -> None:
        for workflow_id in registry.ids:
            workflow = registry.get(workflow_id)
            refs = [ref.model_dump() for ref in workflow.context_refs]
            original = workflow.steps[0]
            step = StepDef(
                id=original.id,
                type="fetch_context",
                inputs=dict(original.inputs) or {"refs": refs},
                outputs=list(original.outputs),
            )
            ctx = FakeCtx(
                params=sample_params_for(workflow),
                resolved_context={"context_refs": refs},
            )
            result = await FetchContextHandler().execute(step, ctx)
            assert result.status is StepStatus.SUCCEEDED, (workflow_id, result.error)
            missing = set(step.outputs) - set(result.outputs)
            assert not missing, (workflow_id, missing)

    asyncio.run(_run())


def test_every_shared_step_declares_its_required_inputs(
    registry: WorkflowRegistry,
) -> None:
    for workflow_id in registry.ids:
        workflow = registry.get(workflow_id)
        for step in workflow.steps:
            if step.type.value == "domain":
                continue
            inputs = step.inputs
            name = step.handler_name
            if name == "llm_infer":
                assert any(
                    key in inputs for key in ("prompt", "messages")
                ), f"{workflow_id}/{step.id} llm_infer needs a prompt"
            elif name == "data_query":
                assert "sql" in inputs or "query" in inputs
            elif name == "mcp_call":
                assert "server" in inputs and "tool" in inputs
            elif name == "git_clone":
                assert any(key in inputs for key in ("repo", "rtl_repo", "repo_ref"))
            elif name == "code_run":
                assert "command" in inputs or "cmd" in inputs
            elif name == "approval_gate":
                approvers = inputs.get("approvers")
                assert approvers, f"{workflow_id}/{step.id} approval gate needs approvers"


def test_l4_workflows_have_dual_control_approval(registry: WorkflowRegistry) -> None:
    l4 = [
        workflow
        for workflow in registry._workflows.values()  # noqa: SLF001 - test introspection
        if workflow.clearance == "L4"
    ]
    assert len(l4) == 12
    for workflow in l4:
        gates = [
            step
            for step in workflow.steps
            if step.handler_name == "approval_gate"
        ]
        assert gates, f"{workflow.id} is L4 without an approval gate"
        assert any(
            str(step.inputs.get("policy") or "") in {"two_party", "dual_control", "four_eyes"}
            and len(step.inputs.get("approvers") or []) >= 2
            for step in gates
        ), f"{workflow.id} needs a two-person gate"

    for workflow_id in ("US-330", "US-331", "US-332"):
        workflow = registry.get(workflow_id)
        assert any(
            step.handler_name == "approval_gate" for step in workflow.steps
        )


def test_registry_rejects_unknown_keys_and_implicit_dependencies(
    tmp_path: Path,
) -> None:
    bad_key = """
id: US-901
title: typo
task_type: review
disribution: [console]
steps:
  - {id: s1, uses: fetch_context, depends_on: []}
"""
    path = tmp_path / "mfg" / "bad.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(bad_key, encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="disribution"):
        WorkflowRegistry.from_directory(tmp_path)

    implicit = """
id: US-902
title: implicit
task_type: review
steps:
  - {id: s1, uses: fetch_context, depends_on: []}
  - {id: s2, uses: notify}
"""
    path.write_text(implicit, encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="depends_on"):
        WorkflowRegistry.from_directory(tmp_path)


def test_registry_rejects_unknown_step_keys(tmp_path: Path) -> None:
    document = """
id: US-904
title: typo step
task_type: review
distribution: [console]
notification: {events: [task.succeeded], channels: [inapp]}
steps:
  - {id: s1, uses: fetch_context, depends_on: [], depend_on: [x]}
"""
    path = tmp_path / "mfg" / "bad.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(document, encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="depend_on"):
        WorkflowRegistry.from_directory(tmp_path)


def test_registry_enforces_declarative_list_bounds(
    registry: WorkflowRegistry,
) -> None:
    params = sample_params_for(registry.get("US-401"))
    params["candidate_refs"] = [{"id": f"w{i}"} for i in range(17)]
    with pytest.raises(ValidationError, match="candidate_refs"):
        registry.validate_submission("US-401", params)


def test_task_view_exposes_checkpoint_uri() -> None:
    spec = TaskSpec(
        id="task-1",
        tenant_id="tenant-1",
        task_type=TaskType.REVIEW,
        checkpoint_uri="s3://cp/1.json",
        checkpoint_step=2,
    )
    view = TaskView.from_spec(spec)
    assert view.checkpoint_uri == "s3://cp/1.json"
    assert view.checkpoint_step == 2


def test_registry_rejects_missing_required_handler_inputs(tmp_path: Path) -> None:
    missing_prompt = """
id: US-903
title: no prompt
task_type: doc
steps:
  - {id: s1, uses: llm_infer, depends_on: [], inputs: {artifacts: [a.md]}}
distribution: [console]
notification: {events: [task.succeeded], channels: [inapp]}
"""
    path = tmp_path / "mfg" / "bad.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(missing_prompt, encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="prompt"):
        WorkflowRegistry.from_directory(tmp_path)


# ---------------------------------------------------------------------------
# MCP path refs / template resolution / named outputs
# ---------------------------------------------------------------------------


def test_mcp_path_ref_parsing_and_validation() -> None:
    server, tool, arguments = parse_mcp_ref(
        "mcp://M-07/model-registry/checkpoints?ids=a,b&meta_only=true"
    )
    assert server == "M-07"
    assert tool == "model-registry/checkpoints"
    assert arguments == {"ids": "a,b", "meta_only": "true"}

    async def _run() -> None:
        handler = FetchContextHandler()
        ok = await handler.execute(
            make_step(
                "fetch_context",
                refs=["mcp://M-07/model-registry/checkpoints?ids=w1"],
            ),
            FakeCtx(),
        )
        assert ok.status is StepStatus.SUCCEEDED, ok.error
        for bad in (
            "mcp://../etc/passwd",
            "mcp://server/a/../../b",
            "mcp://server//x",
            "mcp://server/",
        ):
            result = await handler.execute(
                make_step("fetch_context", refs=[bad]), FakeCtx()
            )
            assert result.status is StepStatus.FATAL, bad

    asyncio.run(_run())


def test_template_resolution_inline_nested_and_lists() -> None:
    ctx = FakeCtx(
        params={"project_space": "org/proj", "candidate_refs": ["w1", "w2"]},
    )
    ctx.step_outputs = {"s1": {"mr_ref": {"repo": "git.internal/a", "mr_id": 7}}}
    assert (
        resolve_templates("s3://${project_space}/input.tar", ctx)
        == "s3://org/proj/input.tar"
    )
    assert resolve_templates("${candidate_refs}", ctx) == ["w1", "w2"]
    assert (
        resolve_templates("mcp://M-01/repo/${s1.mr_ref.repo}/${s1.mr_ref.mr_id}", ctx)
        == "mcp://M-01/repo/git.internal/a/7"
    )
    ctx.resolved_context = {"context_refs": [{"uri": "mcp://x/y"}]}
    assert context_value(ctx, "context_refs") == [{"uri": "mcp://x/y"}]


def test_fetch_context_names_each_declared_output() -> None:
    ctx = FakeCtx(params={"project_space": "org/proj"})
    ctx.mcp = FakeMCP(result={"requirements": [{"id": "r1"}]})
    step = StepDef(
        id="s1",
        type="fetch_context",
        inputs={"refs": ["mcp://alm/reqs"]},
        outputs=["requirements", "workdir"],
    )
    result = asyncio.run(FetchContextHandler().execute(step, ctx))
    assert result.status is StepStatus.SUCCEEDED, result.error
    assert set(result.outputs) >= {"ctx_bundle", "ref_manifest", "requirements", "workdir"}
    assert result.outputs["requirements"] == [{"id": "r1"}]


# ---------------------------------------------------------------------------
# notify owner / approval gates / persistence
# ---------------------------------------------------------------------------


def test_task_owner_uid_is_injected_from_spec() -> None:
    spec = TaskSpec(
        id="task-1",
        tenant_id="tenant-1",
        task_type=TaskType.REVIEW,
        owner_uid="u-42",
        clearance="L3",
    )
    view = TaskView.from_spec(spec)
    assert view.owner_uid == "u-42"
    assert view.clearance == "L3"


def test_notify_uses_task_owner_and_falls_back_without_fatal() -> None:
    async def _run() -> None:
        adapter = FakeNotify()
        ctx = FakeCtx()
        result = await NotifyHandler(adapter=adapter).execute(
            make_step("notify", event="task.succeeded"), ctx
        )
        assert result.status is StepStatus.SUCCEEDED
        assert adapter.events[0][0] == "u-1"

        ctx.task.owner_uid = ""
        degraded = await NotifyHandler(adapter=adapter).execute(
            make_step("notify", event="task.succeeded"), ctx
        )
        assert degraded.status is StepStatus.SUCCEEDED
        assert degraded.outputs["delivered"] is False
        assert degraded.outputs["degraded"] == "missing_owner"

    asyncio.run(_run())


def test_approval_tokens_are_hmac_signed_and_verified() -> None:
    token = sign_approval_token(
        "secret-key", "ap-1", "a" * 64, NOW + timedelta(minutes=5)
    )
    assert verify_approval_token(
        token,
        secret="secret-key",
        approval_id="ap-1",
        args_hash="a" * 64,
        now=NOW,
    )
    assert not verify_approval_token(
        token,
        secret="other-key",
        approval_id="ap-1",
        args_hash="a" * 64,
        now=NOW,
    )
    assert not verify_approval_token(
        token,
        secret="secret-key",
        approval_id="ap-1",
        args_hash="a" * 64,
        now=NOW + timedelta(hours=1),
    )


def test_file_approval_store_persists_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "approvals.json"

    async def _run() -> None:
        store = FileApprovalStore(path)
        from tidal_runtime.step_handlers.approval_gate import ApprovalRecord

        record = ApprovalRecord(
            approval_id="ap-1",
            action="git_push",
            args_hash="a" * 64,
            approvers=("u-1", "u-2"),
            approved_by=(),
            required=2,
            state="pending",
            created_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            token="approval:x",
        )
        await store.upsert(record)
        reopened = FileApprovalStore(path)
        loaded = await reopened.get("ap-1")
        assert loaded == record
        updated = await ApprovalService(reopened, clock=lambda: NOW).approve(
            "ap-1", "u-1"
        )
        assert updated.approved_by == ("u-1",)
        assert (await FileApprovalStore(path).get("ap-1")).approved_by == ("u-1",)

    asyncio.run(_run())


def test_approval_gate_projects_every_declared_output(
    registry: WorkflowRegistry,
) -> None:
    async def _run() -> None:
        for workflow_id, step_id in (("US-422", "s4"), ("US-315", "s6")):
            workflow = registry.get(workflow_id)
            step = next(item for item in workflow.steps if item.id == step_id)
            store = InMemoryApprovalStore()
            handler = ApprovalGateHandler(store, clock=lambda: NOW)
            first = await handler.execute(step, FakeCtx())
            assert first.status is StepStatus.SUSPENDED, (workflow_id, first.error)
            approval_id = first.detail["approval_id"]
            for approver in step.inputs["approvers"]:
                store.approve(approval_id, str(approver), NOW)
            done = await handler.execute(step, FakeCtx())
            assert done.status is StepStatus.SUCCEEDED, (workflow_id, done.error)
            assert set(step.outputs) <= set(done.outputs), workflow_id
            for name in step.outputs:
                value = done.outputs[name]
                if isinstance(value, dict):
                    assert value["token"]
                    assert len(value["approvers"]) >= 2
                else:
                    assert value

    asyncio.run(_run())


def test_approval_service_enforces_approver_expiry_and_rejection(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        store = FileApprovalStore(tmp_path / "approvals.json")
        service = ApprovalService(store, clock=lambda: NOW)
        gate = ApprovalGateHandler(
            store, clock=lambda: NOW, secret="secret-key"
        )
        step = make_step(
            "approval_gate",
            action="export",
            args={"x": 1},
            policy="two_party",
            approvers=["u-1", "u-2"],
        )
        first = await gate.execute(step, FakeCtx())
        assert first.status is StepStatus.SUSPENDED
        approval_id = first.detail["approval_id"]
        with pytest.raises(ValueError):
            await service.approve(approval_id, "intruder")
        await service.approve(approval_id, "u-1")
        await service.approve(approval_id, "u-2")
        done = await gate.execute(step, FakeCtx())
        assert done.status is StepStatus.SUCCEEDED
        assert verify_approval_token(
            done.outputs["approval_token"],
            secret="secret-key",
            approval_id=approval_id,
            args_hash=done.detail["args_hash"],
            now=NOW,
        )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# clearance / distribution / submission security
# ---------------------------------------------------------------------------


def test_submission_rejects_data_level_downgrade(registry: WorkflowRegistry) -> None:
    workflow = registry.get("US-315")
    params = sample_params_for(workflow)
    params["data_level"] = "L2"
    with pytest.raises(ValidationError, match="data_level"):
        registry.validate_submission("US-315", params)

    lower = sample_params_for(registry.get("US-301"))
    lower["data_level"] = "L1"
    with pytest.raises(ValidationError, match="data_level"):
        registry.validate_submission("US-301", lower)


def test_server_security_context_uses_workflow_clearance(
    registry: WorkflowRegistry,
) -> None:
    context = registry.server_security_context("US-315")
    assert context["clearance"] == "L4"
    assert context["data_level"] == "L4"
    assert context["zone"] == "classified"
    assert registry.server_security_context("US-401")["data_level"] == "L3"


def test_submission_rejects_l4_exports_and_undeclared_distribution(
    registry: WorkflowRegistry,
) -> None:
    l4 = sample_params_for(registry.get("US-315"))
    l4["distribution"] = [
        {"kind": "git_push", "host": "git.example", "repo": "a/b", "branch": "x"}
    ]
    with pytest.raises(ValidationError, match="distribution"):
        registry.validate_submission("US-315", l4)

    console_only = sample_params_for(registry.get("US-401"))
    console_only["distribution"] = [
        {"kind": "git_push", "host": "git.example", "repo": "a/b", "branch": "x"}
    ]
    with pytest.raises(ValidationError, match="distribution"):
        registry.validate_submission("US-401", console_only)


def test_resolve_distribution_completes_bare_kinds(registry: WorkflowRegistry) -> None:
    workflow = registry.get("US-407")
    assert "git_push" in workflow.distribution_kinds
    params = sample_params_for(workflow)
    params["distribution"] = [
        {
            "kind": "git_push",
            "host": "git.internal",
            "repo": "team/repo",
            "branch": "tidal/US-407",
        }
    ]
    targets = registry.resolve_distribution("US-407", params)
    kinds = [target.kind for target in targets]
    assert "console" in kinds
    assert "git_push" in kinds


# ---------------------------------------------------------------------------
# handler hardening
# ---------------------------------------------------------------------------


def test_artifact_collect_invalid_size_is_fatal_not_retryable() -> None:
    ctx = FakeCtx()
    step = make_step(
        "artifact_collect",
        artifacts=[{"name": "x", "uri": "s3://a/x", "size": "N/A"}],
    )
    result = asyncio.run(ArtifactCollectHandler().execute(step, ctx))
    assert result.status is StepStatus.FATAL


def test_artifact_collect_materialises_payloads_and_persists_manifest() -> None:
    ctx = FakeCtx()
    step = make_step("artifact_collect", summary_json={"verdict": "PASS"})
    result = asyncio.run(ArtifactCollectHandler().execute(step, ctx))
    assert result.status is StepStatus.SUCCEEDED, result.error
    assert result.outputs["artifact_manifest"]["classification"] == "L3"
    assert result.outputs["artifact_manifest"]["downloadable"] is False
    assert ctx.artifacts.puts
    assert ctx.artifacts.manifests[-1][1]["classification"] == "L3"
    assert "manifest" in result.outputs


def test_dlp_scanner_is_wired_through_build_handlers() -> None:
    calls: list[str] = []
    handlers = build_handlers(dlp_scan=lambda name, data: calls.append(name) or False)
    ctx = FakeCtx()
    ctx.artifacts.files.append(
        SimpleNamespace(name="r.txt", uri="s3://a/r", size=1, sha256="a" * 64)
    )
    ctx.objects = FakeObjects({"s3://a/r": b"data"})
    step = make_step("artifact_collect", artifacts=["r.txt"])
    result = asyncio.run(handlers["artifact_collect"].execute(step, ctx))
    assert result.status is StepStatus.SUCCEEDED
    assert calls == ["r.txt"]


def test_data_query_bounds_limit_substring_and_preserves_trailing_limit() -> None:
    class Adapter:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def query(self, sql, *, timeout_s, max_rows):
            self.sql.append(sql)
            return [{"id": 1}]

    adapter = Adapter()
    handler = DataQueryHandler(adapter=adapter)
    result = asyncio.run(
        handler.execute(
            make_step("data_query", sql="SELECT limit_flag FROM metrics", limit=5),
            FakeCtx(),
        )
    )
    assert result.status is StepStatus.SUCCEEDED
    assert "LIMIT 5" in adapter.sql[-1]
    assert "SELECT * FROM (" in adapter.sql[-1]

    result = asyncio.run(
        handler.execute(
            make_step("data_query", sql="SELECT id FROM t LIMIT 2", limit=5),
            FakeCtx(),
        )
    )
    assert result.status is StepStatus.SUCCEEDED
    assert adapter.sql[-1].endswith("LIMIT 2")


def test_code_run_rejects_absolute_cwd_without_workspace() -> None:
    result = asyncio.run(
        CodeRunHandler(allowed_commands={"python"}).execute(
            make_step("code_run", command=["python", "-c", "print(1)"], cwd="/etc"),
            FakeCtx(),
        )
    )
    assert result.status is StepStatus.FATAL


def test_doc_transform_treats_uri_like_strings_as_sources() -> None:
    objects = FakeObjects({"s3://a/x.md": b"# remote"})
    ctx = FakeCtx(objects=objects)
    result = asyncio.run(
        DocTransformHandler().execute(
            make_step("doc_transform", sources="s3://a/x.md", formats={"to": "txt"}),
            ctx,
        )
    )
    assert result.status is StepStatus.SUCCEEDED, result.error
    assert b"remote" in ctx.artifacts.puts[0][1]


def test_code_run_projects_declared_outputs() -> None:
    ctx = FakeCtx(workspace="/tmp")
    import sys

    step = StepDef(
        id="s1",
        type="code_run",
        inputs={"command": [sys.executable, "-c", "print('ok')"]},
        outputs=["smoke_log", "smoke_ok"],
    )
    result = asyncio.run(
        CodeRunHandler(allowed_commands={Path(sys.executable).name}).execute(step, ctx)
    )
    assert result.status is StepStatus.SUCCEEDED, result.error
    assert result.outputs["smoke_ok"] is True
    assert "ok" in str(result.outputs["smoke_log"])


def test_git_clone_accepts_repo_aliases() -> None:
    class Adapter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        async def clone(self, url: str, ref: str, workspace: str) -> str:
            self.calls.append((url, ref, workspace))
            return "/workspace/repo"

    adapter = Adapter()
    result = asyncio.run(
        GitCloneHandler(adapter=adapter).execute(
            make_step(
                "git_clone",
                rtl_repo={"url": "https://git.internal/a/b.git", "ref": "main"},
            ),
            FakeCtx(),
        )
    )
    assert result.status is StepStatus.SUCCEEDED, result.error
    assert adapter.calls


def test_export_control_lists_are_versioned_and_configurable() -> None:
    from domain_handlers.mfg.handlers.security_audit import ExportControlReview

    handler = ExportControlReview(
        control_lists={
            "version": "2099-01",
            "effective_at": "2099-01-01",
            "sanctioned_countries": ["XX"],
            "controlled_data_types": ["design"],
            "eccn_hints": {"crypto": "5A002"},
        }
    )
    step = StepDef(
        id="s1",
        type="domain",
        uses="export_control_review",
        inputs={
            "mode": "classify",
            "items": [{"id": "i1", "countries": ["XX"], "description": "crypto"}],
        },
    )
    ctx = FakeCtx()
    result = asyncio.run(handler.execute(step, ctx))
    assert result.status is StepStatus.SUCCEEDED, result.error
    payload = ctx.artifacts.puts[0][1].decode("utf-8")
    assert "2099-01" in payload
    assert "XX" in payload


def test_data_query_applies_policy_mask_columns() -> None:
    class Adapter:
        async def query(self, sql, *, timeout_s, max_rows):
            return [{"id": 1, "email": "a@b.c"}]

    ctx = FakeCtx(obligations={"mask_columns": ["email"]})
    result = asyncio.run(
        DataQueryHandler(adapter=Adapter()).execute(
            make_step("data_query", sql="SELECT id, email FROM users"), ctx
        )
    )
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["rows"][0]["email"] == "***"
    assert result.detail["masked_columns"] == ["email"]


def test_rnd_handler_resolves_dollar_output_shorthand() -> None:
    from domain_handlers.rnd import StepDef as DjiStepDef

    token = {
        "token": "approval:v1:1:sig",
        "approvers": ["role:classified-owner", "role:security-officer"],
    }

    class EngineCtx:
        params: dict[str, Any] = {}
        step_outputs = {
            "s1": {
                "tenant_policy": {"node_pool": "classified"},
                "workload_ref": {"id": "eval-1"},
            },
            "s2": {"dual_approval_token": token},
        }
        artifacts = None
        llm = None
        mcp = None
        log = logging.getLogger("test.rnd.refs")

        def should_drain(self) -> bool:
            return False

        def resolve_inputs(self, step):
            return dict(step.inputs)

    handler = rnd_handlers()["classified_isolate"]
    step = DjiStepDef(
        id="s3",
        type="domain",
        uses="classified_isolate",
        inputs={
            "tenant_policy": "${tenant_policy}",
            "workload_ref": "${workload_ref}",
            "dual_approval_token": "${dual_approval_token}",
        },
    )
    result = asyncio.run(handler.execute(step, EngineCtx()))
    assert result.status == "succeeded", result.error
    assert result.outputs["isolation_proof"]["dual_approval"] == [
        "role:classified-owner",
        "role:security-officer",
    ]


def test_llm_infer_defers_metering_to_the_engine() -> None:
    from tidal_runtime.step_handlers.llm_infer import LlmInferHandler

    recorded: list[tuple[int, float]] = []
    ctx = FakeCtx(usage_recorder=lambda *args: recorded.append(args))
    result = asyncio.run(
        LlmInferHandler().execute(make_step("llm_infer", prompt="p"), ctx)
    )
    assert result.status is StepStatus.SUCCEEDED
    assert result.tokens_used == 3
    assert ctx.usage == []
    assert recorded == []


def test_rnd_gate_does_not_authorise_synthetic_metrics() -> None:
    handlers = rnd_handlers()
    from domain_handlers.rnd import LocalContext
    from domain_handlers.rnd import StepDef as DjiStepDef

    eval_step = DjiStepDef(
        id="s3",
        type="domain",
        uses="model_eval",
        inputs={key: key for key in ("verified_refs", "eval_sets", "metrics")},
    )
    eval_ctx = LocalContext(
        inputs={
            "verified_refs": [{"id": "w1"}],
            "eval_sets": [{"id": "d1"}],
            "metrics": ["mAP"],
        },
        params={},
    )
    matrix = asyncio.run(handlers["model_eval"].execute(eval_step, eval_ctx))
    rows = matrix.outputs["matrix_jsonl"]
    assert rows and rows[0]["provenance"] == "synthetic"

    gate_step = DjiStepDef(
        id="s4", type="domain", uses="aggregate_eval", inputs={"matrix_jsonl": "matrix_jsonl"}
    )
    gate_ctx = LocalContext(inputs={"matrix_jsonl": rows}, params={})
    summary = asyncio.run(handlers["aggregate_eval"].execute(gate_step, gate_ctx))
    verdict = summary.outputs["summary_json"]
    assert verdict["gate_enforced"] is False
    assert verdict["verdict"] in {"MANUAL_REVIEW", "NO_DATA"}
    assert summary.outputs["report_md"].splitlines()[0] != "PASS"


# ---------------------------------------------------------------------------
# representative real-handler end-to-end (大型科技制造企业 + 大型科技制造企业)
# ---------------------------------------------------------------------------


class MemoryStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        uri = f"memory://cp/{task_id}/{step}"
        self.blobs[uri] = blob
        return uri

    async def get(self, uri: str) -> bytes:
        return self.blobs[uri]


def _task_for(workflow: WorkflowDef, params: dict[str, Any]):
    return SimpleNamespace(
        id=f"task-{workflow.id}",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=workflow.task_type,
        clearance=workflow.clearance,
        params=params,
    )


class _QueryAdapter:
    """Deterministic data-platform stand-in for periodic SQL steps."""

    async def query(self, sql, *, timeout_s, max_rows):
        del timeout_s, max_rows
        return [{"id": 1, "value": 2, "sql": sql}]


def _engine_handlers() -> dict[str, Any]:
    handlers = build_handlers(
        notifier=FakeNotify(), data_query_adapter=_QueryAdapter()
    )
    handlers.update(rnd_handlers())
    handlers.update(_mfg_handlers())
    return handlers


def _mfg_handlers() -> dict[str, Any]:
    from domain_handlers.mfg import HANDLER_CLASSES

    return {cls.name: cls() for cls in HANDLER_CLASSES}


def _run_engine(workflow_id: str, registry: WorkflowRegistry):
    workflow = registry.get(workflow_id)
    task = _task_for(workflow, sample_params_for(workflow))
    notifier = FakeNotify()
    artifacts = FakeArtifacts()
    ctx = WorkflowContext(
        task=task,
        params=task.params,
        llm=FakeLLM(),
        mcp=FakeMCP(result={"items": [{"id": "w1", "sha256": "a" * 64}]}),
        artifacts=artifacts,
        objects=FakeObjects(),
        notifier=notifier,
        drain_check=lambda: False,
    )
    engine = WorkflowEngine(_engine_handlers(), MemoryStore(), max_parallel=1)
    return asyncio.run(engine.run(workflow, task, ctx)), artifacts


def test_shared_engine_runs_us301_with_real_handlers(registry: WorkflowRegistry) -> None:
    run, artifacts = _run_engine("US-301", registry)
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert artifacts.puts


def test_shared_engine_runs_us401_with_real_handlers(registry: WorkflowRegistry) -> None:
    run, artifacts = _run_engine("US-401", registry)
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert artifacts.puts


# ---------------------------------------------------------------------------
# every shared step satisfies its declared output contract
# ---------------------------------------------------------------------------


def test_every_shared_step_produces_its_declared_outputs(
    registry: WorkflowRegistry,
) -> None:
    class QueryAdapter:
        async def query(self, sql, *, timeout_s, max_rows):
            return [{"id": 1, "value": 2}]

    class CloneAdapter:
        async def clone(self, url: str, ref: str, workspace: str) -> str:
            return "/workspace/repo"

    handlers = build_handlers(
        notifier=FakeNotify(),
        data_query_adapter=QueryAdapter(),
        git_clone_adapter=CloneAdapter(),
    )
    skip = {"code_run", "approval_gate", "git_push", "file_sync"}

    async def _run() -> None:
        for workflow_id in registry.ids:
            workflow = registry.get(workflow_id)
            params = sample_params_for(workflow)
            for step in workflow.steps:
                name = step.handler_name
                if (
                    step.type.value == "domain"
                    or (step.uses or "").startswith("domain.")
                    or name in skip
                ):
                    continue
                ctx = FakeCtx(params=params)
                if name == "artifact_collect":
                    declared = step.inputs.get("artifacts") or step.inputs.get("items")
                    if isinstance(declared, list):
                        for item in declared:
                            if isinstance(item, str):
                                ctx.artifacts.files.append(
                                    SimpleNamespace(
                                        name=item,
                                        uri=f"s3://artifacts/{item}",
                                        size=1,
                                        sha256="a" * 64,
                                    )
                                )
                result = await handlers[name].execute(step, ctx)
                assert result.status is StepStatus.SUCCEEDED, (
                    workflow_id,
                    step.id,
                    name,
                    result.error,
                )
                missing = set(step.outputs) - set(result.outputs)
                assert not missing, (workflow_id, step.id, name, missing)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# heartbeat resume signal / production adapter wiring
# ---------------------------------------------------------------------------


def test_heartbeat_reports_checkpoint_uri_for_drain_recovery() -> None:
    from tidal_runtime.clients.heartbeat import HeartbeatLoop, HeartbeatResponse

    class Transport:
        def __init__(self) -> None:
            self.payloads: list[dict[str, Any]] = []

        async def send(self, payload):
            self.payloads.append(dict(payload))
            return HeartbeatResponse()

    ctx = SimpleNamespace(
        task=SimpleNamespace(id="task-1"),
        current_step=2,
        checkpoint_step=2,
        latest_checkpoint_uri="s3://cp/task-1/step-2.json",
        usage=SimpleNamespace(tokens=3, cpu_seconds=0.1),
        heartbeat=SimpleNamespace(
            failures=0,
            drain_requested=False,
            timed_out=False,
            token_budget_remaining=None,
            last_response_at=None,
        ),
    )
    transport = Transport()
    assert asyncio.run(HeartbeatLoop(ctx, transport).send_once())
    assert transport.payloads[0]["checkpoint_uri"] == (
        "s3://cp/task-1/step-2.json"
    )
    assert transport.payloads[0]["checkpoint_step"] == 2


def test_http_adapters_and_production_builder(monkeypatch) -> None:
    from tidal_runtime.step_handlers import build_production_handlers
    from tidal_runtime.step_handlers.http_adapters import (
        HttpDataQueryAdapter,
        HttpFileSyncAdapter,
    )

    class Response:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if url.endswith("/data/query"):
                return Response({"data": [{"id": 1}]})
            return Response({"data": {"uri": "files://u-1/a.txt"}})

    client = Client()

    async def _run() -> None:
        rows = await HttpDataQueryAdapter(
            "http://platform", lambda: "tok", client=client
        ).query("SELECT 1", timeout_s=1.0, max_rows=10)
        assert rows == [{"id": 1}]
        uri = await HttpFileSyncAdapter(
            "http://platform", lambda: "tok", client=client
        ).put(tenant_id="t", owner_uid="u-1", path="u/u-1/a.txt", blob=b"x")
        assert uri == "files://u-1/a.txt"

    asyncio.run(_run())
    assert client.calls[0][1]["json"]["sql"] == "SELECT 1"
    assert client.calls[1][1]["json"]["owner_uid"] == "u-1"

    monkeypatch.setenv("TIDAL_DATA_QUERY_URL", "http://platform")
    monkeypatch.setenv("TIDAL_FILE_SYNC_URL", "http://platform")
    handlers = build_production_handlers(lambda: "tok")
    assert handlers["data_query"]._adapter is not None  # noqa: SLF001
    assert handlers["file_sync"]._adapter is not None  # noqa: SLF001

PERIODIC_STORY_IDS = (
    "US-210",
    "US-213",
    "US-214",
    "US-217",
    "US-231",
    "US-235",
    "US-238",
    "US-242",
    "US-244",
    "US-246",
    "US-247",
    "US-249",
    "US-252",
    "US-254",
)


def test_shared_engine_runs_every_periodic_story(
    registry: WorkflowRegistry,
) -> None:
    """The 14 subscription presets must execute through the real DAG engine."""

    for workflow_id in PERIODIC_STORY_IDS:
        run, artifacts = _run_engine(workflow_id, registry)
        assert run.is_complete, workflow_id
        assert set(run.step_states.values()) == {"done"}, workflow_id
        assert artifacts.puts, workflow_id


def test_periodic_stories_do_not_share_a_generic_clone_dag(
    registry: WorkflowRegistry,
) -> None:
    """Every periodic story carries its own query/analysis DAG (iteration 9).

    The review rejected the earlier 14 identical ``llm_infer -> artifact ->
    notify`` clones: each story must ask its own data questions and produce
    story-specific evidence.
    """

    signatures: dict[str, tuple[Any, ...]] = {}
    for workflow_id in PERIODIC_STORY_IDS:
        workflow = registry.get(workflow_id)
        assert len(workflow.steps) >= 4, workflow_id
        signature = tuple(
            (step.handler_name, tuple(step.outputs)) for step in workflow.steps
        )
        assert signature not in signatures.values(), (
            f"{workflow_id} clones {signatures.get(signature)}"
        )
        signatures[workflow_id] = signature
        assert "artifact_collect" in {step.handler_name for step in workflow.steps}
        assert "notify" in {step.handler_name for step in workflow.steps}

    data_queries = {
        workflow_id: sum(
            1
            for step in registry.get(workflow_id).steps
            if step.handler_name == "data_query"
        )
        for workflow_id in PERIODIC_STORY_IDS
    }
    # US-210 (dead links + terminology) and US-246 (current vs previous period)
    # are the clearest acceptance criteria from the review.
    assert data_queries["US-210"] >= 2
    assert data_queries["US-246"] >= 2
    assert data_queries["US-217"] >= 2
    assert all(count >= 1 for count in data_queries.values()), data_queries

    us246 = registry.get("US-246")
    prompts = " ".join(str(step.inputs.get("prompt", "")) for step in us246.steps)
    assert "环比" in prompts
    us210 = registry.get("US-210")
    us210_prompt = " ".join(
        str(step.inputs.get("prompt", "")) for step in us210.steps
    )
    assert "死链" in us210_prompt and "术语" in us210_prompt
