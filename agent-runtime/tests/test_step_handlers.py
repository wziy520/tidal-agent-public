"""Tests for the 12 shared step handlers and the workflow registry.

Run with: PYTHONPATH=platform:agent-runtime platform/.venv/bin/python -m pytest
agent-runtime/tests -q
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from services.runner.workflow_engine import (
    WorkflowContext,
    WorkflowEngine,
)
from tidal.distribution import DistributionTarget
from tidal.models import TaskType
from tidal.workflow import StepDef, StepResult, StepStatus, WorkflowDef

from tidal_runtime.errors import FatalError, RetryableError
from tidal_runtime.step_handlers import (
    SHARED_HANDLER_NAMES,
    ApprovalGateHandler,
    ArtifactCollectHandler,
    CodeRunHandler,
    DataQueryHandler,
    DocTransformHandler,
    FetchContextHandler,
    FileSyncHandler,
    GitCloneHandler,
    GitPushHandler,
    InMemoryApprovalStore,
    LlmInferHandler,
    MCPCallHandler,
    NotifyHandler,
    build_handlers,
)
from tidal_runtime.step_handlers.base import context_value, resolve_templates
from tidal_runtime.step_handlers.git_push import HttpDistributorAdapter
from tidal_runtime.workflow_registry import (
    AmbiguousWorkflow,
    UnknownWorkflow,
    WorkflowRegistry,
    WorkflowRegistryError,
)

NOW = datetime(2026, 11, 22, 21, 0, tzinfo=UTC)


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
    def __init__(self, content: str = "answer", total_tokens: int = 3) -> None:
        self.content = content
        self.total_tokens = total_tokens
        self.calls: list[tuple[list[dict[str, str]], str]] = []

    async def chat(self, messages, model, **kwargs):
        self.calls.append((list(messages), model))
        return SimpleNamespace(
            content=self.content,
            usage=SimpleNamespace(
                prompt_tokens=1,
                completion_tokens=max(0, self.total_tokens - 1),
                total_tokens=self.total_tokens,
            ),
        )


class FakeArtifacts:
    def __init__(self) -> None:
        self.files: list[Any] = []
        self.puts: list[tuple[str, bytes]] = []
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

    async def write_manifest(self, handler: str) -> str:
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


class FakeCtx:
    def __init__(self, **overrides: Any) -> None:
        task = SimpleNamespace(
            id="task-1",
            tenant_id="tenant-1",
            owner_uid="u-1",
            params={},
            model_alias="deepseek-v4.1-flash-1017",
        )
        self.task = task
        self.llm = FakeLLM()
        self.mcp = FakeMCP()
        self.artifacts = FakeArtifacts()
        self.objects = FakeObjects()
        self.checkpoints = None
        self.log = logging.getLogger("test.workflow")
        self.params: dict[str, Any] = {}
        self.resolved_context: dict[str, Any] = {}
        self.step_outputs: dict[str, Any] = {}
        self.usage: list[tuple[int, float]] = []
        self.notifier = None
        for key, value in overrides.items():
            setattr(self, key, value)

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage.append((tokens, cpu_seconds))


def make_step(uses: str, **inputs: Any) -> StepDef:
    return StepDef(id="s1", type="domain", uses=uses, inputs=inputs)


# ---------------------------------------------------------------------------
# common helpers
# ---------------------------------------------------------------------------


def test_shared_handler_names_cover_the_twelve_steps() -> None:
    assert frozenset(
        {
            "fetch_context",
            "git_clone",
            "git_push",
            "mcp_call",
            "llm_infer",
            "code_run",
            "doc_transform",
            "data_query",
            "file_sync",
            "notify",
            "approval_gate",
            "artifact_collect",
        }
    ) == SHARED_HANDLER_NAMES
    handlers = build_handlers()
    assert set(handlers) == SHARED_HANDLER_NAMES
    assert all(handler.name == name for name, handler in handlers.items())


def test_context_value_and_template_resolution() -> None:
    ctx = FakeCtx(params={"report_name": "r.md", "n": 2})
    ctx.resolved_context = {"owner_uid": "u-9"}
    assert context_value(ctx, "owner_uid") == "u-9"
    assert context_value(ctx, "report_name") == "r.md"
    assert context_value(ctx, "missing", "fallback") == "fallback"
    assert resolve_templates("${params.report_name}", ctx) == "r.md"
    assert resolve_templates("${report_name}", ctx) == "r.md"
    assert resolve_templates({"n": "${params.n}"}, ctx) == {"n": 2}


# ---------------------------------------------------------------------------
# fetch_context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_context_resolves_mcp_refs_and_snapshots() -> None:
    ctx = FakeCtx()
    handler = FetchContextHandler()
    step = make_step(
        "fetch_context",
        refs=["mcp://gitlab/list_repos", "snapshot:s3://bucket/input.tar"],
    )
    result = await handler.execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert ctx.mcp.calls[0][:2] == ("gitlab", "list_repos")
    manifest = result.outputs["ref_manifest"]
    assert [item["status"] for item in manifest] == ["resolved", "referenced"]
    assert "snapshot:s3://bucket/input.tar" in result.outputs["ctx_bundle"]


@pytest.mark.asyncio
async def test_fetch_context_degrades_to_snapshot_when_connector_fails() -> None:
    ctx = FakeCtx(mcp=FakeMCP(error=RuntimeError("connector down")))
    ctx.resolved_context = {"snapshot:gitlab": {"cached": True}}
    step = make_step("fetch_context", refs=["mcp://gitlab/list_repos"])
    result = await FetchContextHandler().execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["ref_manifest"][0]["status"] == "degraded"
    assert result.outputs["ctx_bundle"]["mcp://gitlab/list_repos"] == {"cached": True}


@pytest.mark.asyncio
async def test_fetch_context_without_fallback_is_retryable() -> None:
    ctx = FakeCtx(mcp=FakeMCP(error=RuntimeError("down")))
    step = make_step(
        "fetch_context",
        refs=[{"uri": "mcp:gitlab#list_repos", "optional": False}],
    )
    result = await FetchContextHandler().execute(step, ctx)
    assert result.status is StepStatus.RETRYABLE


@pytest.mark.asyncio
async def test_fetch_context_trims_oversized_payload() -> None:
    ctx = FakeCtx(mcp=FakeMCP(result={"blob": "x" * 1000}))
    step = make_step("fetch_context", refs=["mcp://gitlab/list_repos"])
    result = await FetchContextHandler(max_result_bytes=100).execute(step, ctx)
    manifest = result.outputs["ref_manifest"][0]
    assert manifest["truncated"] is True
    assert result.outputs["ctx_bundle"]["mcp://gitlab/list_repos"]["truncated"] is True


# ---------------------------------------------------------------------------
# git_clone / git_push
# ---------------------------------------------------------------------------


class FakeClone:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def clone(self, url: str, ref: str, workspace: str) -> str:
        self.calls.append((url, ref))
        if self.error is not None:
            raise self.error
        return f"{workspace}/repo"


@pytest.mark.asyncio
async def test_git_clone_uses_scoped_adapter() -> None:
    adapter = FakeClone()
    ctx = FakeCtx()
    step = make_step(
        "git_clone", repo="https://git.example/org/repo", ref="main"
    )
    result = await GitCloneHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["workspace"].endswith("/repo")
    assert adapter.calls == [("https://git.example/org/repo", "main")]


@pytest.mark.asyncio
async def test_git_clone_rejects_unsafe_url() -> None:
    ctx = FakeCtx()
    step = make_step("git_clone", repo="file:///etc/passwd", ref="main")
    result = await GitCloneHandler(adapter=FakeClone()).execute(step, ctx)
    assert result.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_git_clone_transport_failure_is_retryable() -> None:
    ctx = FakeCtx()
    step = make_step("git_clone", repo="https://git.example/o/r", ref="main")
    result = await GitCloneHandler(
        adapter=FakeClone(error=RuntimeError("network"))
    ).execute(step, ctx)
    assert result.status is StepStatus.RETRYABLE


class FakePush:
    def __init__(self, outcome: dict[str, Any] | None = None, error=None) -> None:
        self.outcome = outcome or {"state": "delivered", "result_ref": "abc123"}
        self.error = error
        self.calls: list[tuple[Any, Any, bytes]] = []

    async def push(self, *, task, target, patch: bytes) -> dict[str, Any]:
        self.calls.append((task, target, patch))
        if self.error is not None:
            raise self.error
        return self.outcome


GIT_TARGET = {
    "kind": "git_push",
    "host": "git.example",
    "repo": "org/repo",
    "branch": "tidal/US-301",
}


@pytest.mark.asyncio
async def test_git_push_delegates_to_distributor_adapter() -> None:
    adapter = FakePush()
    ctx = FakeCtx()
    step = make_step("git_push", target=GIT_TARGET, patch="diff --git a b")
    result = await GitPushHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["commit_sha"] == "abc123"
    assert adapter.calls[0][2] == b"diff --git a b"
    assert adapter.calls[0][1].branch == "tidal/US-301"


@pytest.mark.asyncio
async def test_git_push_conflict_falls_back_to_mr() -> None:
    adapter = FakePush(
        {"state": "conflict_mr", "mr_url": "https://git.example/mr/1"}
    )
    ctx = FakeCtx()
    step = make_step("git_push", target=GIT_TARGET, patch="x")
    result = await GitPushHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["mr_url"] == "https://git.example/mr/1"
    assert result.detail["conflict"] is True


@pytest.mark.asyncio
async def test_git_push_upstream_failure_is_retryable() -> None:
    ctx = FakeCtx()
    step = make_step("git_push", target=GIT_TARGET, patch="x")
    result = await GitPushHandler(
        adapter=FakePush(error=RuntimeError("host down"))
    ).execute(step, ctx)
    assert result.status is StepStatus.RETRYABLE


# ---------------------------------------------------------------------------
# mcp_call / llm_infer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_call_marks_untrusted_result() -> None:
    ctx = FakeCtx(mcp=FakeMCP(result={"rows": [1]}))
    step = make_step("mcp_call", server="gitlab", tool="get_file", args={"path": "a"})
    result = await MCPCallHandler().execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["tool_result"] == {"rows": [1]}
    assert result.detail["untrusted"] is True
    assert ctx.mcp.calls == [("gitlab", "get_file", {"path": "a"})]


@pytest.mark.asyncio
async def test_mcp_call_rejects_invalid_identifiers() -> None:
    ctx = FakeCtx()
    step = make_step("mcp_call", server="../etc", tool="get_file")
    result = await MCPCallHandler().execute(step, ctx)
    assert result.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_mcp_call_retryable_error_classified() -> None:
    class RetryableError(Exception):
        code = "retryable"

    ctx = FakeCtx(mcp=FakeMCP(error=RetryableError("upstream 503")))
    step = make_step("mcp_call", server="gitlab", tool="get_file")
    result = await MCPCallHandler().execute(step, ctx)
    assert result.status is StepStatus.RETRYABLE


@pytest.mark.asyncio
async def test_llm_infer_meters_tokens() -> None:
    ctx = FakeCtx(llm=FakeLLM(content="summary", total_tokens=7))
    step = make_step("llm_infer", prompt="summarise", model="deepseek-v4.1-flash-1017")
    result = await LlmInferHandler().execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert result.outputs["completion"] == "summary"
    assert result.outputs["tokens"] == 7
    assert result.tokens_used == 7
    assert ctx.usage == [(7, 0.0)]


@pytest.mark.asyncio
async def test_llm_infer_enforces_token_budget() -> None:
    ctx = FakeCtx(llm=FakeLLM(total_tokens=50))
    step = make_step("llm_infer", prompt="p", budget_tokens=10)
    result = await LlmInferHandler().execute(step, ctx)
    assert result.status is StepStatus.FATAL
    assert "budget" in (result.error or "")


# ---------------------------------------------------------------------------
# code_run
# ---------------------------------------------------------------------------


def _python_command(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.mark.asyncio
async def test_code_run_executes_allowlisted_command() -> None:
    ctx = FakeCtx()
    step = make_step("code_run", command=_python_command("print('ok')"))
    result = await CodeRunHandler(allowed_commands={Path(sys.executable).name}).execute(
        step, ctx
    )
    assert result.status is StepStatus.SUCCEEDED
    assert "ok" in result.outputs["stdout"]
    assert result.outputs["exit"] == 0


@pytest.mark.asyncio
async def test_code_run_maps_exit_codes() -> None:
    handler = CodeRunHandler(allowed_commands={Path(sys.executable).name})

    retryable = await handler.execute(
        make_step("code_run", command=_python_command("raise SystemExit(2)")),
        FakeCtx(),
    )
    assert retryable.status is StepStatus.RETRYABLE

    preempted = await handler.execute(
        make_step("code_run", command=_python_command("raise SystemExit(75)")),
        FakeCtx(),
    )
    assert preempted.status is StepStatus.PREEMPTED

    fatal = await handler.execute(
        make_step("code_run", command=_python_command("raise SystemExit(1)")),
        FakeCtx(),
    )
    assert fatal.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_code_run_rejects_shell_and_unknown_commands() -> None:
    handler = CodeRunHandler(allowed_commands={"python"})
    shell = await handler.execute(
        make_step("code_run", command=["sh", "-c", "echo pwned"]), FakeCtx()
    )
    assert shell.status is StepStatus.FATAL
    assert "not allowlisted" in (shell.error or "")


# ---------------------------------------------------------------------------
# doc_transform / data_query
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_doc_transform_renders_docx_and_watermark() -> None:
    ctx = FakeCtx()
    step = make_step(
        "doc_transform",
        sources=[{"name": "notes.md", "media_type": "md", "data": b"# Title\nbody"}],
        formats={"to": "docx"},
        watermark="CONFIDENTIAL",
    )
    result = await DocTransformHandler().execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    import io
    import zipfile

    name, payload = ctx.artifacts.puts[0]
    assert name.endswith(".docx")
    assert payload.startswith(b"PK")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        document = archive.read("word/document.xml").decode("utf-8")
    assert "CONFIDENTIAL" in document
    assert result.outputs["documents"][0]["uri"].startswith("memory://")


@pytest.mark.asyncio
async def test_doc_transform_rejects_executables() -> None:
    ctx = FakeCtx()
    step = make_step(
        "doc_transform",
        sources=[{"name": "evil.md", "media_type": "md", "data": b"MZbinary"}],
        formats={"to": "txt"},
    )
    result = await DocTransformHandler().execute(step, ctx)
    assert result.status is StepStatus.FATAL


class FakeData:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else [{"id": 1, "email": "a@b.c"}]
        self.sql: list[str] = []

    async def query(self, sql: str, *, timeout_s: float, max_rows: int):
        self.sql.append(sql)
        return list(self.rows)


@pytest.mark.asyncio
async def test_data_query_enforces_limit_and_masks_columns() -> None:
    adapter = FakeData()
    ctx = FakeCtx()
    step = make_step(
        "data_query",
        sql="SELECT id, email FROM users",
        limit=5,
        mask_columns=["email"],
    )
    result = await DataQueryHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert "LIMIT 5" in adapter.sql[0]
    assert result.outputs["rows"][0]["email"] != "a@b.c"
    assert result.outputs["row_count"] == 1


@pytest.mark.asyncio
async def test_data_query_rejects_writes_and_truncates_rows() -> None:
    handler = DataQueryHandler(adapter=FakeData())
    forbidden = await handler.execute(
        make_step("data_query", sql="UPDATE users SET admin=true"), FakeCtx()
    )
    assert forbidden.status is StepStatus.FATAL

    handler = DataQueryHandler(adapter=FakeData(rows=[{"id": 1}, {"id": 2}, {"id": 3}]))
    truncated = await handler.execute(
        make_step("data_query", sql="SELECT id FROM users", max_rows=2), FakeCtx()
    )
    assert truncated.status is StepStatus.SUCCEEDED
    assert truncated.outputs["row_count"] == 2
    assert truncated.outputs["truncated"] is True


# ---------------------------------------------------------------------------
# file_sync / notify
# ---------------------------------------------------------------------------


class FakeFiles:
    def __init__(self) -> None:
        self.files: list[tuple[str, str, str, bytes]] = []

    async def put(self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes) -> str:
        self.files.append((tenant_id, owner_uid, path, blob))
        return f"files://{owner_uid}/{path}"


@pytest.mark.asyncio
async def test_file_sync_writes_under_owner_prefix() -> None:
    adapter = FakeFiles()
    ctx = FakeCtx()
    step = make_step(
        "file_sync",
        path_prefix="u/u-1/US-302/",
        artifacts={"report.txt": b"hello"},
    )
    result = await FileSyncHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert adapter.files[0][0:3] == ("tenant-1", "u-1", "u/u-1/US-302/report.txt")
    assert result.outputs["file_uris"] == ["files://u-1/u/u-1/US-302/report.txt"]


@pytest.mark.asyncio
async def test_file_sync_rejects_cross_owner_prefix() -> None:
    ctx = FakeCtx()
    step = make_step(
        "file_sync", path_prefix="u/u-2/US-302/", artifacts={"a.txt": b"x"}
    )
    result = await FileSyncHandler(adapter=FakeFiles()).execute(step, ctx)
    assert result.status is StepStatus.FATAL
    assert "owner" in (result.error or "")


class FakeNotify:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        self.events.append((uid, event, payload))


@pytest.mark.asyncio
async def test_notify_targets_owner_only() -> None:
    adapter = FakeNotify()
    ctx = FakeCtx()
    step = make_step(
        "notify", event="task.succeeded", summary="done", deeplink="tidal://t/1"
    )
    result = await NotifyHandler(adapter=adapter).execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    assert adapter.events[0][0:2] == ("u-1", "task.succeeded")
    assert adapter.events[0][2] == {"summary": "done", "deeplink": "tidal://t/1"}


@pytest.mark.asyncio
async def test_notify_rejects_other_uid() -> None:
    ctx = FakeCtx()
    step = make_step("notify", uid="u-2", event="task.succeeded")
    result = await NotifyHandler(adapter=FakeNotify()).execute(step, ctx)
    assert result.status is StepStatus.FATAL
    assert "owner" in (result.error or "")


# ---------------------------------------------------------------------------
# approval_gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_gate_suspends_then_issues_token_after_two_approvals() -> None:
    store = InMemoryApprovalStore()
    notifier = FakeNotify()
    handler = ApprovalGateHandler(store, notifier=notifier, clock=lambda: NOW)
    ctx = FakeCtx()
    step = make_step(
        "approval_gate",
        action="git_push",
        args={"branch": "tidal/x"},
        approvers=["u-1", "u-2"],
        policy="two_party",
    )
    first = await handler.execute(step, ctx)
    assert first.status is StepStatus.SUSPENDED
    approval_id = first.detail["approval_id"]
    assert {uid for uid, _event, _payload in notifier.events} == {"u-1", "u-2"}

    store.approve(approval_id, "u-1", NOW)
    second = await handler.execute(step, ctx)
    assert second.status is StepStatus.SUSPENDED

    store.approve(approval_id, "u-2", NOW)
    third = await handler.execute(step, ctx)
    assert third.status is StepStatus.SUCCEEDED
    assert third.outputs["approval_token"]
    assert third.outputs["approval_id"] == approval_id


@pytest.mark.asyncio
async def test_approval_gate_rejects_changed_arguments() -> None:
    store = InMemoryApprovalStore()
    handler = ApprovalGateHandler(store, clock=lambda: NOW)
    ctx = FakeCtx()
    step = make_step(
        "approval_gate",
        approval_id="ap-1",
        action="git_push",
        args={"branch": "a"},
        policy="two_party",
        approvers=["u-1", "u-2"],
    )
    first = await handler.execute(step, ctx)
    assert first.status is StepStatus.SUSPENDED
    store.approve("ap-1", "u-1", NOW)
    store.approve("ap-1", "u-2", NOW)
    changed = make_step(
        "approval_gate",
        approval_id="ap-1",
        action="git_push",
        args={"branch": "b"},
        policy="two_party",
        approvers=["u-1", "u-2"],
    )
    result = await handler.execute(changed, ctx)
    assert result.status is StepStatus.FATAL
    assert "changed" in (result.error or "")


@pytest.mark.asyncio
async def test_approval_gate_policy_none_is_auto_approved() -> None:
    handler = ApprovalGateHandler(InMemoryApprovalStore(), clock=lambda: NOW)
    step = make_step("approval_gate", action="read", policy="none")
    result = await handler.execute(step, FakeCtx())
    assert result.status is StepStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_approval_gate_expired_approval_is_rejected() -> None:
    store = InMemoryApprovalStore()
    later = NOW + timedelta(hours=1)
    first_handler = ApprovalGateHandler(store, clock=lambda: NOW, ttl_s=300)
    step = make_step(
        "approval_gate", action="push", args={}, policy="two_party",
        approvers=["u-1", "u-2"],
    )
    first = await first_handler.execute(step, FakeCtx())
    approval_id = first.detail["approval_id"]
    store.approve(approval_id, "u-1", NOW)
    store.approve(approval_id, "u-2", NOW)
    later_handler = ApprovalGateHandler(store, clock=lambda: later)
    result = await later_handler.execute(step, FakeCtx())
    assert result.status is StepStatus.FATAL
    assert "expired" in (result.error or "")


# ---------------------------------------------------------------------------
# artifact_collect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_collect_builds_manifest_and_blocks_l3_download() -> None:
    ctx = FakeCtx()
    ctx.artifacts.files.append(
        SimpleNamespace(name="report.json", uri="s3://a/r", size=10, sha256="a" * 64)
    )
    step = make_step("artifact_collect", artifacts=["report.json"], classification="L3")
    result = await ArtifactCollectHandler().execute(step, ctx)
    assert result.status is StepStatus.SUCCEEDED
    manifest = result.outputs["artifact_manifest"]
    assert manifest["downloadable"] is False
    assert manifest["files"] == [
        {"name": "report.json", "uri": "s3://a/r", "size": 10, "sha256": "a" * 64}
    ]
    assert result.artifacts["report.json"] == "s3://a/r"
    assert result.outputs["manifest_uri"] == ctx.artifacts.manifest_uri


@pytest.mark.asyncio
async def test_artifact_collect_dlp_blocks_matching_content() -> None:
    ctx = FakeCtx(objects=FakeObjects({"s3://a/secret.txt": b"TOP SECRET"}))
    ctx.artifacts.files.append(
        SimpleNamespace(name="secret.txt", uri="s3://a/secret.txt", size=10, sha256="b" * 64)
    )
    step = make_step("artifact_collect", artifacts=["secret.txt"])
    result = await ArtifactCollectHandler(
        dlp_scan=lambda name, data: "TOP SECRET" in data.decode("latin-1")
    ).execute(step, ctx)
    assert result.status is StepStatus.FATAL
    assert "dlp" in (result.error or "")


@pytest.mark.asyncio
async def test_artifact_collect_unknown_name_is_fatal() -> None:
    ctx = FakeCtx()
    step = make_step("artifact_collect", artifacts=["missing.json"])
    result = await ArtifactCollectHandler().execute(step, ctx)
    assert result.status is StepStatus.FATAL


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


MFG_YAML = """
id: US-301
title: nightly MISRA
task_type: code_eval
priority: P0
domain_cell: rnd
window: rnd-default
clearance: L3
params_schema:
  extends: CommonEnvelope
  branches: {type: "list[str]", len: "1..3"}
context_refs:
  - snapshot:s3://${project_space}/input.tar
  - mcp:gitlab#list_repos
steps:
  - {id: s1, uses: fetch_context, depends_on: [], outputs: [workdir], checkpoint: false}
  - {id: s2, uses: misra_check, depends_on: [s1], retry: {max: 1, backoff: exp}, checkpoint: per_branch}
  - {id: s3, uses: artifact_collect, depends_on: [s2], inputs: [report.json], outputs: [manifest]}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false, path_prefix: "u/${owner_uid}/US-301/"}
notification: {events: [task.succeeded], channels: [im]}
"""

RND_YAML = """
id: US-401
title: model evaluation
task_type: review
clearance: L2
params_schema:
  extends: CommonEnvelope
steps:
  - {id: s1, uses: fetch_context, needs: [], checkpoint: false}
  - {id: s2, uses: model_eval, needs: [s1], retry: {max: 1}}
distribution: [{kind: console}]
notification: {events: [task.succeeded]}
"""


def _write_workflow(root: Path, group: str, name: str, text: str) -> Path:
    directory = root / group
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def _task(task_type=TaskType.CODE_EVAL, params=None):
    return SimpleNamespace(task_type=task_type, params=params or {})


def test_registry_loads_yaml_definitions_and_normalises_them(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check"}
    )
    assert len(registry) == 1
    workflow = registry.get("US-301")
    assert workflow.steps[0].checkpoint is False
    assert workflow.steps[1].type.value == "domain"
    assert workflow.steps[1].retry == 1
    assert workflow.steps[1].checkpoint is True
    assert workflow.steps[2].inputs == {"report.json": "report.json"}
    assert [target.kind for target in workflow.distribution] == ["console"]
    assert workflow.domain_cell == "rnd"


def test_registry_routes_by_workflow_id_and_unique_task_type(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    _write_workflow(tmp_path, "rnd", "us-401.yaml", RND_YAML)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check", "model_eval"}
    )
    assert registry.find(_task(params={"workflow_id": "US-301"})).id == "US-301"
    assert registry.find(_task(TaskType.REVIEW)).id == "US-401"
    assert registry.find(_task(TaskType.DOC)) is None
    with pytest.raises(UnknownWorkflow):
        registry.find(_task(params={"workflow_id": "US-999"}))
    with pytest.raises(UnknownWorkflow):
        registry.get("US-999")


def test_registry_rejects_ambiguous_task_type_routing(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    second = MFG_YAML.replace("US-301", "US-302")
    _write_workflow(tmp_path, "mfg", "us-302.yaml", second)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check"}
    )
    with pytest.raises(AmbiguousWorkflow):
        registry.find(_task(TaskType.CODE_EVAL))
    assert registry.find(_task(params={"workflow_id": "US-302"})).id == "US-302"


def test_registry_validates_handler_existence(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    with pytest.raises(WorkflowRegistryError, match="misra_check"):
        WorkflowRegistry.from_directory(tmp_path)


def test_registry_rejects_cycles(tmp_path: Path) -> None:
    cyclic = MFG_YAML.replace(
        "{id: s1, uses: fetch_context, depends_on: []",
        "{id: s1, uses: fetch_context, depends_on: [s3]",
    )
    _write_workflow(tmp_path, "mfg", "us-301.yaml", cyclic)
    with pytest.raises(WorkflowRegistryError):
        WorkflowRegistry.from_directory(tmp_path, domain_handlers={"misra_check"})


def test_registry_rejects_duplicate_ids(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    _write_workflow(tmp_path, "rnd", "us-301-copy.yaml", MFG_YAML)
    with pytest.raises(WorkflowRegistryError, match="duplicate"):
        WorkflowRegistry.from_directory(tmp_path, domain_handlers={"misra_check"})


def test_registry_rejects_invalid_params_schema(tmp_path: Path) -> None:
    invalid = """
id: US-301
title: bad schema
task_type: code_eval
params_schema: nope
steps:
  - {id: s1, uses: fetch_context, checkpoint: false}
"""
    _write_workflow(tmp_path, "mfg", "us-301.yaml", invalid)
    with pytest.raises(WorkflowRegistryError, match="params_schema"):
        WorkflowRegistry.from_directory(tmp_path)


def test_registry_accepts_multi_document_yaml(tmp_path: Path) -> None:
    combined = MFG_YAML + "---\n" + RND_YAML
    _write_workflow(tmp_path, "mfg", "all.yaml", combined)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check", "model_eval"}
    )
    assert len(registry) == 2
    assert registry.catalog()[0]["id"] in {"US-301", "US-401"}


def test_registry_empty_directory_is_valid(tmp_path: Path) -> None:
    registry = WorkflowRegistry.from_directory(tmp_path)
    assert len(registry) == 0
    assert registry.find(_task()) is None


class MemoryStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def put(self, task_id: str, step: int, blob: bytes) -> str:
        uri = f"memory://cp/{task_id}/{step}"
        self.blobs[uri] = blob
        return uri

    async def get(self, uri: str) -> bytes:
        return self.blobs[uri]


class ArtifactDomainHandler:
    name = "misra_check_patch"

    async def execute(self, step, ctx):
        artifacts = {}
        for name in step.outputs:
            artifacts[name] = await ctx.artifacts.put(name, b"{}")
        return StepResult.ok(
            outputs={name: uri for name, uri in artifacts.items()},
            artifacts=artifacts,
        )


class RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def notify(self, uid, event, payload):
        self.events.append(event)


@pytest.mark.asyncio
async def test_shared_engine_runs_real_us301_definition_end_to_end() -> None:
    from domain_handlers.mfg import HANDLER_NAMES as mfg_handlers
    from domain_handlers.rnd import build_handlers as rnd_handlers

    registry = WorkflowRegistry.load(
        domain_handlers=set(mfg_handlers) | set(rnd_handlers())
    )
    workflow = registry.get("US-301")
    task = SimpleNamespace(
        id="task-301",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_EVAL,
        params={"project_space": "org/proj", "branches": ["main", "release"]},
    )
    notifier = RecordingNotifier()
    handler_notifier = FakeNotify()
    handlers = build_handlers(
        notifier=handler_notifier,
        overrides={"misra_check_patch": ArtifactDomainHandler()},
    )
    ctx = WorkflowContext(
        task=task,
        params=task.params,
        mcp=FakeMCP(result={"items": []}),
        llm=FakeLLM(content="summary"),
        artifacts=FakeArtifacts(),
        objects=FakeObjects(),
        notifier=handler_notifier,
        drain_check=lambda: False,
    )
    run = await WorkflowEngine(
        handlers, MemoryStore(), notifier=notifier
    ).run(workflow, task, ctx)
    assert run.is_complete
    assert set(run.step_states.values()) == {"done"}
    assert "task.succeeded" in notifier.events
    assert [event for _uid, event, _payload in handler_notifier.events] == [
        "task.succeeded"
    ]


@pytest.mark.asyncio
async def test_engine_adapts_third_party_domain_handler_contract() -> None:
    from domain_handlers.mfg.handlers.software import MisraCheckPatch

    workflow = WorkflowDef(
        id="US-301",
        title="real 大型科技制造企业 handler",
        task_type=TaskType.CODE_EVAL,
        steps=[
            StepDef(
                id="s1",
                type="domain",
                uses="misra_check_patch",
                inputs={"workdir": "/workspace", "branches": ["main", "release"]},
                outputs=["report.json", "coverage.json", "fix.patch"],
            )
        ],
        distribution=[DistributionTarget(kind="console")],
    )
    task = SimpleNamespace(
        id="task-301b",
        tenant_id="tenant-1",
        owner_uid="u-1",
        task_type=TaskType.CODE_EVAL,
        params={"branches": ["main", "release"]},
    )
    ctx = WorkflowContext(
        task=task,
        params=task.params,
        artifacts=FakeArtifacts(),
        llm=None,
        drain_check=lambda: False,
    )
    run = await WorkflowEngine(
        {"misra_check_patch": MisraCheckPatch()}, MemoryStore()
    ).run(workflow, task, ctx)
    assert run.is_complete
    assert run.step_states["s1"] == "done"
    assert set(run.artifacts) >= {"report.json", "coverage.json", "fix.patch"}


def test_registry_loads_all_135_real_definitions() -> None:
    from domain_handlers.mfg import HANDLER_NAMES as mfg_handlers
    from domain_handlers.rnd import build_handlers as rnd_handlers

    names = set(mfg_handlers) | set(rnd_handlers())
    registry = WorkflowRegistry.load(domain_handlers=names)
    assert len(registry) == 150  # 149 story definitions + shared code-review wedge
    story_ids = [workflow_id for workflow_id in registry.ids if workflow_id.startswith("US-")]
    assert len(story_ids) == 149
    assert "US-210" in story_ids and "US-301" in story_ids
    assert story_ids[-1] == "US-466"
    for workflow_id in registry.ids:
        workflow = registry.get(workflow_id)
        assert workflow.steps
        assert workflow.task_type
    assert registry.get("US-423").steps[1].args == {"mode": "firmware"}
    assert registry.get("US-401").domains == ["algorithm"]
    assert "git_push" in registry.get("US-407").distribution_kinds


def test_registry_validates_submission_params(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check"}
    )
    params = {
        "project_space": "org/proj",
        "domain_cell": "rnd",
        "branches": ["main"],
    }
    validated = registry.validate_submission("US-301", params)
    assert validated == params
    with pytest.raises(Exception, match="branches"):
        registry.validate_submission("US-301", {"domain_cell": "rnd"})


# ---------------------------------------------------------------------------
# additional branch coverage
# ---------------------------------------------------------------------------


class FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeHttpClient:
    def __init__(self, response: FakeHttpResponse) -> None:
        self.response = response
        self.calls: list[str] = []

    async def post(self, url: str, **kwargs: Any) -> FakeHttpResponse:
        self.calls.append(url)
        return self.response


@pytest.mark.asyncio
async def test_git_push_validates_target_and_adapter_contract() -> None:
    ctx = FakeCtx()
    missing_adapter = await GitPushHandler().execute(
        make_step("git_push", target=GIT_TARGET, patch="x"), ctx
    )
    assert missing_adapter.status is StepStatus.FATAL
    missing_target = await GitPushHandler(adapter=FakePush()).execute(
        make_step("git_push", patch="x"), ctx
    )
    assert missing_target.status is StepStatus.FATAL
    wrong_kind = dict(GIT_TARGET, kind="file_sync")
    bad_target = await GitPushHandler(adapter=FakePush()).execute(
        make_step("git_push", target=wrong_kind, patch="x"), ctx
    )
    assert bad_target.status is StepStatus.FATAL
    failed = await GitPushHandler(
        adapter=FakePush({"state": "failed", "error": "rejected"})
    ).execute(make_step("git_push", target=GIT_TARGET, patch="x"), ctx)
    assert failed.status is StepStatus.RETRYABLE
    surprising = await GitPushHandler(adapter=FakePush({"state": "weird"})).execute(
        make_step("git_push", target=GIT_TARGET, patch="x"), ctx
    )
    assert surprising.status is StepStatus.RETRYABLE
    from_targets = await GitPushHandler(adapter=FakePush()).execute(
        make_step("git_push", distribution=[GIT_TARGET], patch="x"), ctx
    )
    assert from_targets.status is StepStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_git_push_http_adapter_parses_distributor_envelope() -> None:
    client = FakeHttpClient(
        FakeHttpResponse(
            200,
            {
                "data": [
                    {
                        "target": {"kind": "git_push"},
                        "state": "delivered",
                        "result_ref": "sha-1",
                    }
                ]
            },
        )
    )
    adapter = HttpDistributorAdapter("http://distributor", lambda: "tok", client=client)
    outcome = await adapter.push(
        task=SimpleNamespace(id="task-1"),
        target=DistributionTarget.model_validate(GIT_TARGET),
        patch=b"",
    )
    assert outcome["result_ref"] == "sha-1"
    assert client.calls == ["http://distributor/internal/v1/distribute/task-1"]
    failing = HttpDistributorAdapter(
        "http://distributor", lambda: None,
        client=FakeHttpClient(FakeHttpResponse(503, {})),
    )
    with pytest.raises(RuntimeError):
        await failing.push(
            task=SimpleNamespace(id="task-1"),
            target=DistributionTarget.model_validate(GIT_TARGET),
            patch=b"",
        )


@pytest.mark.asyncio
async def test_code_run_validates_commands_cwd_and_timeout() -> None:
    handler = CodeRunHandler(allowed_commands={Path(sys.executable).name})
    empty = await handler.execute(make_step("code_run", command=[]), FakeCtx())
    assert empty.status is StepStatus.FATAL
    traversal = await handler.execute(
        make_step("code_run", command=_python_command("print(1)"), cwd="../etc"),
        FakeCtx(),
    )
    assert traversal.status is StepStatus.FATAL
    escape = await handler.execute(
        make_step("code_run", command=_python_command("print(1)"), cwd="/etc"),
        FakeCtx(workspace="/tmp/workspace"),
    )
    assert escape.status is StepStatus.FATAL
    missing = await CodeRunHandler(allowed_commands={"definitely-not-real"}).execute(
        make_step("code_run", command=["definitely-not-real"]), FakeCtx()
    )
    assert missing.status is StepStatus.FATAL
    timed_out = await handler.execute(
        make_step(
            "code_run",
            command=_python_command("import time; time.sleep(5)"),
            timeout_s=0.05,
        ),
        FakeCtx(),
    )
    assert timed_out.status is StepStatus.FATAL
    assert timed_out.detail["exit"] == 76


@pytest.mark.asyncio
async def test_doc_transform_formats_and_source_variants() -> None:
    for target, suffix in [
        ("txt", ".txt"),
        ("md", ".md"),
        ("html", ".html"),
        ("json", ".json"),
    ]:
        ctx = FakeCtx()
        result = await DocTransformHandler().execute(
            make_step(
                "doc_transform",
                sources=[{"name": "a.md", "media_type": "md", "data": b"# hi"}],
                formats={"to": target},
            ),
            ctx,
        )
        assert result.status is StepStatus.SUCCEEDED
        assert ctx.artifacts.puts[0][0].endswith(suffix)

    ctx = FakeCtx(objects=FakeObjects({"s3://a/x.md": b"# remote"}))
    by_uri = await DocTransformHandler().execute(
        make_step(
            "doc_transform",
            sources=[{"name": "x.md", "media_type": "md", "uri": "s3://a/x.md"}],
            formats={"to": "txt"},
        ),
        ctx,
    )
    assert by_uri.status is StepStatus.SUCCEEDED
    assert b"remote" in ctx.artifacts.puts[0][1]

    ctx = FakeCtx()
    ctx.artifacts = None
    fallback = await DocTransformHandler().execute(
        make_step(
            "doc_transform",
            sources={"a.md": b"# x"},
            formats={"to": "txt"},
        ),
        ctx,
    )
    assert fallback.status is StepStatus.SUCCEEDED
    assert ctx.objects.puts

    for bad in (
        make_step("doc_transform", sources=[{"name": "x.md"}], formats={"to": "txt"}),
        make_step("doc_transform", sources=[42], formats={"to": "txt"}),
        make_step(
            "doc_transform",
            sources=[{"name": "../evil", "media_type": "md", "data": b"x"}],
            formats={"to": "txt"},
        ),
        make_step(
            "doc_transform",
            sources=[{"name": "a.md", "media_type": "md", "data": b"x"}],
            formats={"to": "exe"},
        ),
    ):
        result = await DocTransformHandler().execute(bad, FakeCtx())
        assert result.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_artifact_collect_variants() -> None:
    ctx = FakeCtx()
    ctx.artifacts.files.append(
        SimpleNamespace(name="all.json", uri="s3://a/all", size=1, sha256="c" * 64)
    )
    implicit = await ArtifactCollectHandler().execute(
        make_step("artifact_collect"), ctx
    )
    assert implicit.status is StepStatus.SUCCEEDED
    assert implicit.outputs["artifact_manifest"]["files"][0]["name"] == "all.json"

    direct = await ArtifactCollectHandler().execute(
        make_step(
            "artifact_collect",
            artifacts=[{"name": "x.json", "uri": "s3://a/x", "size": 2, "sha256": "d" * 64}],
        ),
        ctx,
    )
    assert direct.status is StepStatus.SUCCEEDED

    ctx = FakeCtx()
    ctx.artifacts = None
    fallback = await ArtifactCollectHandler().execute(
        make_step(
            "artifact_collect",
            artifacts=[{"name": "x.json", "uri": "s3://a/x", "size": 2, "sha256": "d" * 64}],
        ),
        ctx,
    )
    assert fallback.status is StepStatus.SUCCEEDED
    assert ctx.objects.puts[0][0] == "artifacts/manifest.json"

    for bad in (
        make_step("artifact_collect", artifacts=42),
        make_step("artifact_collect", artifacts=[42]),
        make_step("artifact_collect", artifacts=[{"name": "x"}]),
    ):
        result = await ArtifactCollectHandler().execute(bad, FakeCtx())
        assert result.status is StepStatus.FATAL

    ctx = FakeCtx()
    ctx.artifacts.files.append(
        SimpleNamespace(name="r.json", uri="s3://missing/r", size=1, sha256="e" * 64)
    )
    unreadable = await ArtifactCollectHandler(
        dlp_scan=lambda name, data: False
    ).execute(make_step("artifact_collect", artifacts=["r.json"]), ctx)
    assert unreadable.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_file_sync_rejects_unsafe_inputs() -> None:
    cases = [
        make_step("file_sync", path_prefix="/abs/", artifacts={"a.txt": b"x"}),
        make_step("file_sync", path_prefix="u/u-1/../x/", artifacts={"a.txt": b"x"}),
        make_step("file_sync", path_prefix="bad prefix/", artifacts={"a.txt": b"x"}),
        make_step("file_sync", path_prefix="reports/", artifacts={"a.txt": b"x"}),
        make_step("file_sync", path_prefix="users/u-2/", artifacts={"a.txt": b"x"}),
        make_step("file_sync", path_prefix="u/u-1/", artifacts=["a.txt"]),
        make_step("file_sync", path_prefix="u/u-1/", artifacts={"a/b.txt": b"x"}),
    ]
    for step in cases:
        result = await FileSyncHandler(adapter=FakeFiles()).execute(step, FakeCtx())
        assert result.status is StepStatus.FATAL
    no_adapter = await FileSyncHandler().execute(
        make_step("file_sync", path_prefix="u/u-1/", artifacts={"a.txt": b"x"}),
        FakeCtx(),
    )
    assert no_adapter.status is StepStatus.FATAL
    ctx = FakeCtx()
    ctx.task.owner_uid = ""
    no_owner = await FileSyncHandler(adapter=FakeFiles()).execute(
        make_step("file_sync", path_prefix="u/u-1/", artifacts={"a.txt": b"x"}), ctx
    )
    assert no_owner.status is StepStatus.FATAL


@pytest.mark.asyncio
async def test_llm_infer_messages_and_failure_modes() -> None:
    ctx = FakeCtx()
    messages = await LlmInferHandler().execute(
        make_step(
            "llm_infer",
            messages=[{"role": "system", "content": "be terse"}],
            model="deepseek-v4.1-flash-1017",
        ),
        ctx,
    )
    assert messages.status is StepStatus.SUCCEEDED
    assert ctx.llm.calls[0][0] == [{"role": "system", "content": "be terse"}]

    missing = await LlmInferHandler().execute(make_step("llm_infer"), FakeCtx())
    assert missing.status is StepStatus.FATAL

    retryable = await LlmInferHandler().execute(
        make_step("llm_infer", prompt="p"),
        FakeCtx(llm=FakeLLMError(RetryableError("503"))),
    )
    assert retryable.status is StepStatus.RETRYABLE
    fatal = await LlmInferHandler().execute(
        make_step("llm_infer", prompt="p"),
        FakeCtx(llm=FakeLLMError(FatalError("bad request"))),
    )
    assert fatal.status is StepStatus.FATAL


class FakeLLMError:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def chat(self, messages, model, **kwargs):
        raise self.error


@pytest.mark.asyncio
async def test_approval_gate_validation_and_rejection() -> None:
    store = InMemoryApprovalStore()
    handler = ApprovalGateHandler(store, clock=lambda: NOW)
    ctx = FakeCtx()
    unknown = await handler.execute(
        make_step("approval_gate", action="x", policy="maybe"), ctx
    )
    assert unknown.status is StepStatus.FATAL
    bad_args = await handler.execute(
        make_step("approval_gate", action="x", policy="two_party", args=[]),
        ctx,
    )
    assert bad_args.status is StepStatus.FATAL
    no_approvers = await handler.execute(
        make_step("approval_gate", action="x", policy="two_party"), ctx
    )
    assert no_approvers.status is StepStatus.FATAL

    step = make_step(
        "approval_gate", action="push", args={}, policy="two_party",
        approvers=["u-1", "u-2"],
    )
    first = await handler.execute(step, ctx)
    approval_id = first.detail["approval_id"]
    store.approve(approval_id, "u-1", NOW)
    store.approve(approval_id, "u-1", NOW)
    still = await handler.execute(step, ctx)
    assert still.status is StepStatus.SUSPENDED
    store.approve(approval_id, "u-2", NOW)
    store.reject(approval_id)
    rejected = await handler.execute(step, ctx)
    assert rejected.status is StepStatus.FATAL
    assert "rejected" in (rejected.error or "")


@pytest.mark.asyncio
async def test_approval_gate_store_failure_and_notifier_failure() -> None:
    class BrokenStore:
        async def get(self, approval_id):
            raise RuntimeError("store down")

        async def upsert(self, record):  # pragma: no cover - not reached
            raise RuntimeError

    class BrokenNotifier:
        async def notify(self, uid, event, payload):
            raise RuntimeError("im down")

    step = make_step(
        "approval_gate", action="push", args={}, policy="two_party",
        approvers=["u-1", "u-2"],
    )
    broken = await ApprovalGateHandler(BrokenStore(), clock=lambda: NOW).execute(
        step, FakeCtx()
    )
    assert broken.status is StepStatus.RETRYABLE
    suspended = await ApprovalGateHandler(
        InMemoryApprovalStore(), notifier=BrokenNotifier(), clock=lambda: NOW
    ).execute(step, FakeCtx())
    assert suspended.status is StepStatus.SUSPENDED


@pytest.mark.asyncio
async def test_fetch_context_ref_variants() -> None:
    ctx = FakeCtx()
    ctx.params = {"context_refs": ["snapshot:s3://b/x"]}
    from_params = await FetchContextHandler().execute(
        make_step("fetch_context"), ctx
    )
    assert from_params.status is StepStatus.SUCCEEDED
    assert from_params.outputs["ref_manifest"][0]["status"] == "referenced"

    ctx = FakeCtx()
    ctx.resolved_context = {"s3://b/y": {"cached": 1}}
    resolved = await FetchContextHandler().execute(
        make_step("fetch_context", refs=["s3://b/y"]), ctx
    )
    assert resolved.outputs["ref_manifest"][0]["status"] == "resolved"

    invalid = await FetchContextHandler().execute(
        make_step("fetch_context", refs=["mcp://../bad"]), FakeCtx()
    )
    assert invalid.status is StepStatus.FATAL
    fatal = await FetchContextHandler().execute(
        make_step(
            "fetch_context",
            refs=[{"uri": "mcp://gitlab/x", "optional": False}],
        ),
        FakeCtx(mcp=FakeMCP(error=FatalError("pin mismatch"))),
    )
    assert fatal.status is StepStatus.FATAL
    mapping = await FetchContextHandler().execute(
        make_step(
            "fetch_context",
            refs=[{"uri": "snapshot:s3://c/z", "optional": False}],
        ),
        FakeCtx(),
    )
    assert mapping.status is StepStatus.SUCCEEDED


def test_registry_route_and_catalog(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "mfg", "us-301.yaml", MFG_YAML)
    _write_workflow(tmp_path, "rnd", "us-401.yaml", RND_YAML)
    registry = WorkflowRegistry.from_directory(
        tmp_path, domain_handlers={"misra_check", "model_eval"}
    )
    assert registry.route(TaskType.REVIEW).id == "US-401"
    assert registry.route("code_eval", workflow_id="US-301").id == "US-301"
    assert registry.route("code_eval", {"template": "US-301"}).id == "US-301"
    with pytest.raises(UnknownWorkflow):
        registry.route("doc")
    catalog = registry.catalog()
    assert {item["id"] for item in catalog} == {"US-301", "US-401"}
    assert catalog[0]["step_count"] == 3


def test_registry_load_helpers_and_flat_files(tmp_path: Path) -> None:
    flat = tmp_path / "flat.yaml"
    flat.write_text(MFG_YAML, encoding="utf-8")
    registry = WorkflowRegistry.load(tmp_path, domain_handlers={"misra_check"})
    assert registry.ids == ("US-301",)
    from tidal_runtime.workflow_registry import load_registry

    assert load_registry(tmp_path, domain_handlers={"misra_check"}).get("US-301")


def test_registry_rejects_malformed_documents(tmp_path: Path) -> None:
    (tmp_path / "mfg").mkdir()
    (tmp_path / "mfg" / "bad.yaml").write_text("id: [unclosed", encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="cannot read"):
        WorkflowRegistry.from_directory(tmp_path)

    (tmp_path / "mfg" / "bad.yaml").write_text("- 1\n- 2\n", encoding="utf-8")
    with pytest.raises(WorkflowRegistryError, match="object"):
        WorkflowRegistry.from_directory(tmp_path)

    minimal = """
id: US-1
title: t
task_type: code_eval
distribution: [console]
notification: {events: [task.succeeded], channels: [inapp]}
__BODY__
steps:
  - {id: s1, uses: fetch_context, checkpoint: false}
"""
    for body, fragment in [
        ("distribution: [42]", "distribution target"),
        ("distribution: not-a-list", "distribution must be a list"),
        ("notification: nope", "notification"),
        ("context_refs: nope", "context_refs"),
        ("params_schema: {x: nope}", "params_schema field"),
        ("params_schema: {extends: [1]}", "extends"),
    ]:
        (tmp_path / "mfg" / "bad.yaml").write_text(
            minimal.replace("__BODY__", body), encoding="utf-8"
        )
        with pytest.raises(WorkflowRegistryError, match=fragment):
            WorkflowRegistry.from_directory(tmp_path)

    (tmp_path / "mfg" / "bad.yaml").write_text(
        minimal.replace("__BODY__", ""), encoding="utf-8"
    )
    registry = WorkflowRegistry.from_directory(tmp_path)
    assert registry.get("US-1").steps[0].checkpoint is False

    (tmp_path / "mfg" / "bad.yaml").write_text(
        "id: US-2\ntitle: t\nsteps: [42]\n", encoding="utf-8"
    )
    with pytest.raises(WorkflowRegistryError, match="step #0"):
        WorkflowRegistry.from_directory(tmp_path)

    (tmp_path / "mfg" / "bad.yaml").write_text(
        "id: US-3\ntitle: t\ntask_type: code_eval\n"
        "distribution: [console]\n"
        "notification: {events: [task.succeeded], channels: [inapp]}\n"
        "steps:\n  - {id: s1, uses: fetch_context}\n"
        "  - {id: s2, uses: notify}\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkflowRegistryError, match="depends_on"):
        WorkflowRegistry.from_directory(tmp_path)

    (tmp_path / "mfg" / "bad.yaml").write_text(
        "id: US-4\ntitle: t\ntask_type: code_eval\nsteps:\n"
        "  - {id: s1, uses: unknown_tool}\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkflowRegistryError, match="unknown_tool"):
        WorkflowRegistry.from_directory(tmp_path)

    (tmp_path / "mfg" / "bad.yaml").write_text(
        "id: US-5\ntitle: t\nsteps:\n  - {id: s1, uses: fetch_context}\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkflowRegistryError, match="task_type"):
        WorkflowRegistry.from_directory(tmp_path)