"""Built-in MCP connector adapters: tool roundtrips, pinning, audit, safety."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from services.mcpgateway.connectors.base import (
    RecordingAuditSink,
    StaticCredentialProvider,
    create_connector_app,
)
from services.mcpgateway.connectors.ci import (
    build_gitlab_ci_connector,
    build_jenkins_connector,
)
from services.mcpgateway.connectors.git import build_git_connector
from services.mcpgateway.connectors.harbor import build_harbor_connector
from services.mcpgateway.connectors.http import UpstreamFailure
from services.mcpgateway.connectors.im import build_im_connector
from services.mcpgateway.connectors.knowledge import build_knowledge_connector
from services.mcpgateway.connectors.storage import build_storage_connector
from services.mcpgateway.hashing import schema_hash, tool_uid

HEADERS = {
    "content-type": "application/json",
    "accept": "application/json",
    "x-tidal-tenant": "tenant-1",
    "x-tidal-uid": "u-1",
    "x-tidal-task": "task-1",
}
APPROVAL = {"x-tidal-approval-token": "approval-token-1"}


class Upstream:
    """Mock upstream recording every request and routing by path."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for prefix in sorted(self.routes, key=len, reverse=True):
            if path.startswith(prefix):
                return self.routes[prefix](request)
        return httpx.Response(404, json={"message": "no route"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _provider() -> StaticCredentialProvider:
    return StaticCredentialProvider(
        {
            ("gitlab", "tenant-1"): {"PRIVATE-TOKEN": "s3cr3t"},
            ("dept-git", "tenant-1"): {"PRIVATE-TOKEN": "dept-secret"},
            ("jenkins", "tenant-1"): {"Authorization": "Basic dXNlcjp0b2tlbg=="},
            ("argo", "tenant-1"): {"PRIVATE-TOKEN": "ci-secret"},
            ("wiki", "tenant-1"): {"Authorization": "Bearer wiki-secret"},
            ("object-store", "tenant-1"): {
                "Authorization": "Bearer storage-secret",
                "access_token": "storage-token",
            },
            ("file-space", "tenant-1"): {"Authorization": "Bearer files-secret"},
            ("wecom", "tenant-1"): {"access_token": "wecom-token"},
            ("feishu", "tenant-1"): {"Authorization": "Bearer feishu-token"},
            ("harbor", "tenant-1"): {"Authorization": "Basic cm9ib3Q6c2VjcmV0"},
        }
    )


def _client(connector) -> httpx.AsyncClient:
    app = create_connector_app(connector)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://adapter.test"
    )


async def _call(
    client: httpx.AsyncClient,
    server: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    approval: bool = False,
    extra: dict[str, str] | None = None,
    tool_uid_header: str | None = None,
) -> dict[str, Any]:
    headers = {**HEADERS, "mcp-method": "tools/call", "mcp-name": tool}
    headers.update(APPROVAL if approval else {})
    if tool_uid_header:
        headers["mcp-tool-uid"] = tool_uid_header
    headers.update(extra or {})
    response = await client.post(
        f"/mcp/{server}",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "r1",
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    return response.json()


async def _list(client: httpx.AsyncClient, server: str) -> dict[str, Any]:
    response = await client.post(
        f"/mcp/{server}",
        headers={**HEADERS, "mcp-method": "tools/list"},
        json={"jsonrpc": "2.0", "id": "r1", "method": "tools/list"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ok(payload: dict[str, Any]) -> dict[str, Any]:
    assert payload["result"]["isError"] is False, payload
    return payload["result"]["structuredContent"]


def _err(payload: dict[str, Any]) -> dict[str, Any]:
    assert payload["result"]["isError"] is True, payload
    return payload["result"]["structuredContent"]["error"]


def _git(upstream: Upstream, **overrides) -> Any:
    return build_git_connector(
        server_name="gitlab",
        base_url="https://git.example.com",
        credentials=_provider(),
        transport=upstream.transport,
        **overrides,
    )


async def test_catalog_builds_all_p0_connectors_and_rejects_unknown_kind() -> None:
    from services.mcpgateway.connectors.catalog import (
        P0_SERVER_NAMES,
        ConnectorConfig,
        build_connectors,
    )

    configs = {
        name: ConnectorConfig(
            server_name=name,
            base_url="https://example.com",
            kind=(
                "git"
                if name in {"gitlab", "dept-git"}
                else "jenkins"
                if name == "jenkins"
                else "gitlab-ci"
                if name == "argo"
                else "wiki"
                if name == "wiki"
                else "storage"
                if name in {"object-store", "file-space"}
                else "wecom"
                if name == "wecom"
                else "feishu"
            ),
        )
        for name in P0_SERVER_NAMES
    }
    built = build_connectors(configs, credentials=_provider())
    assert set(built) == set(P0_SERVER_NAMES)
    assert set(built["gitlab"]._tools) >= {"git.list_repos", "git.create_merge_request"}  # noqa: SLF001
    with pytest.raises(ValueError):
        build_connectors(
            {"bad": ConnectorConfig("bad", "https://example.com", "unknown")},
            credentials=_provider(),
        )


async def test_every_connector_tool_is_stably_pinned() -> None:
    upstream = Upstream({})
    connectors = [
        _git(upstream),
        build_git_connector(
            server_name="dept-git",
            base_url="https://git.dept.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_jenkins_connector(
            base_url="https://jenkins.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_gitlab_ci_connector(
            base_url="https://gitlab.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_knowledge_connector(
            base_url="https://wiki.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_storage_connector(
            server_name="object-store",
            base_url="https://s3.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_storage_connector(
            server_name="file-space",
            base_url="https://files.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_im_connector(
            server_name="wecom",
            provider="wecom",
            base_url="https://qyapi.weixin.qq.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_im_connector(
            server_name="feishu",
            provider="feishu",
            base_url="https://open.feishu.cn",
            credentials=_provider(),
            transport=upstream.transport,
        ),
        build_harbor_connector(
            base_url="https://harbor.example.com",
            credentials=_provider(),
            transport=upstream.transport,
        ),
    ]
    for connector in connectors:
        async with _client(connector) as client:
            body = await _list(client, connector.server_name)
        tools = body["result"]["tools"]
        assert tools
        for tool in tools:
            expected = tool_uid(
                connector.server_name, tool["name"], schema_hash(tool)
            )
            assert tool["_meta"]["tidal"]["tool_uid"] == expected
            assert connector.tool_uid(tool["name"]) == expected


async def test_wrong_server_method_headers_and_gateway_token() -> None:
    upstream = Upstream({})
    connector = _git(upstream, gateway_token="gw-token")
    async with _client(connector) as client:
        missing = await client.post(
            "/mcp/other",
            headers={**HEADERS, "mcp-method": "tools/list"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert missing.status_code == 404
        denied = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "tools/list"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert denied.status_code == 401
        batch = await client.post(
            "/mcp/gitlab",
            headers={
                **HEADERS,
                "mcp-method": "tools/list",
                "x-tidal-gateway-token": "gw-token",
            },
            json=[{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
        )
        assert batch.json()["error"]["code"] == -32600
        no_method = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "x-tidal-gateway-token": "gw-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert no_method.json()["error"]["code"] == -32600
        ping = await client.post(
            "/mcp/gitlab",
            headers={
                **HEADERS,
                "mcp-method": "ping",
                "x-tidal-gateway-token": "gw-token",
            },
            json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
        )
        assert ping.json()["result"] == {}


async def test_git_roundtrip_injects_credentials_and_drops_inbound_auth() -> None:
    def list_repos(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": 7,
                    "path_with_namespace": "org/app",
                    "default_branch": "main",
                    "visibility": "private",
                    "extra_secret": "must-not-leak",
                }
            ],
        )

    upstream = Upstream({"/api/v4/projects": list_repos})
    connector = _git(upstream)
    async with _client(connector) as client:
        body = await _call(
            client,
            "gitlab",
            "git.list_repos",
            {"query": "app", "limit": 10},
            extra={"Authorization": "Bearer sandbox-token"},
        )
    payload = _ok(body)
    assert payload["items"][0]["path_with_namespace"] == "org/app"
    assert "extra_secret" not in payload["items"][0]
    request = upstream.requests[0]
    assert request.headers["private-token"] == "s3cr3t"
    assert request.headers.get("authorization") is None
    assert request.url.params["search"] == "app"


async def test_git_get_file_truncates_and_hashes() -> None:
    upstream = Upstream(
        {"/api/v4/projects/org/app/repository/files": lambda request: httpx.Response(200, content=b"x" * 1000)}
    )
    connector = _git(upstream, max_file_bytes=100)
    async with _client(connector) as client:
        body = await _call(
            client, "gitlab", "git.get_file", {"repo": "org/app", "path": "README.md"}
        )
    payload = _ok(body)
    assert payload["truncated"] is True
    assert payload["size"] == 1000
    assert len(payload["content"]) == 100
    assert len(payload["sha256"]) == 64


async def test_git_mr_requires_approval_allowlisted_branch_and_is_idempotent() -> None:
    upstream = Upstream(
        {
            "/api/v4/projects/org/app/merge_requests": lambda request: httpx.Response(
                201, json={"iid": 4, "state": "opened", "web_url": "https://mr/4", "token": "leak"}
            )
        }
    )
    connector = _git(upstream)
    args = {
        "repo": "org/app",
        "source_branch": "feature/x",
        "target_branch": "main",
        "title": "Fix",
        "idempotency_key": "idem-000001",
    }
    async with _client(connector) as client:
        denied = await _call(client, "gitlab", "git.create_merge_request", args)
        assert _err(denied)["code"] == "APPROVAL_REQUIRED"
        assert upstream.requests == []

        blocked_branch = {**args, "target_branch": "production"}
        denied_target = await _call(
            client, "gitlab", "git.create_merge_request", blocked_branch, approval=True
        )
        assert _err(denied_target)["code"] == "TARGET_BRANCH_DENIED"
        assert upstream.requests == []

        created = await _call(
            client, "gitlab", "git.create_merge_request", args, approval=True
        )
        payload = _ok(created)
        assert payload["iid"] == 4
        assert "token" not in payload
        assert len(upstream.requests) == 1

        replay = await _call(
            client, "gitlab", "git.create_merge_request", args, approval=True
        )
        assert _ok(replay) == payload
        assert len(upstream.requests) == 1

        conflict = await _call(
            client,
            "gitlab",
            "git.create_merge_request",
            {**args, "title": "Different"},
            approval=True,
        )
        assert _err(conflict)["code"] == "IDEMPOTENCY_CONFLICT"


async def test_git_clone_returns_bounded_archive() -> None:
    archive = b"tarball-bytes" * 200
    upstream = Upstream(
        {"/api/v4/projects/org/app/repository/archive": lambda request: httpx.Response(200, content=archive)}
    )
    connector = _git(upstream, max_archive_bytes=1024)
    async with _client(connector) as client:
        body = await _call(
            client,
            "gitlab",
            "git.clone_repository",
            {"repo": "org/app", "ref": "main", "max_bytes": 1024},
        )
    payload = _ok(body)
    assert payload["truncated"] is True
    assert base64.b64decode(payload["content_base64"]) == archive[:1024]


async def test_jenkins_logs_and_trigger() -> None:
    log = "\n".join(f"line-{index}" for index in range(1, 601)).encode()

    def crumb(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "crumb-value"}
        )

    def build(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, content=b"")
        return httpx.Response(200, json={"number": 12, "result": "SUCCESS", "building": False})

    upstream = Upstream(
        {
            "/crumbIssuer": crumb,
            "/job/build/12/consoleText": lambda request: httpx.Response(200, content=log),
            "/job/build": build,
            "/job/build/lastBuild": build,
        }
    )
    connector = build_jenkins_connector(
        base_url="https://jenkins.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        tail = await _call(
            client, "jenkins", "ci.get_log_tail", {"job": "build", "build": 12}
        )
        payload = _ok(tail)
        assert payload["returned"] == 500
        assert payload["lines"][-1] == "line-600"
        assert payload["truncated"] is True

        status = await _call(client, "jenkins", "ci.get_status", {"job": "build"})
        assert _ok(status)["result"] == "SUCCESS"

        denied = await _call(
            client,
            "jenkins",
            "ci.trigger_build",
            {"job": "build", "idempotency_key": "idem-jenkins-1"},
        )
        assert _err(denied)["code"] == "APPROVAL_REQUIRED"

        triggered = await _call(
            client,
            "jenkins",
            "ci.trigger_build",
            {"job": "build", "parameters": {"BRANCH": "main"}, "idempotency_key": "idem-jenkins-1"},
            approval=True,
        )
        assert _ok(triggered)["queued"] is True
        post = [item for item in upstream.requests if item.method == "POST"][0]
        assert post.headers["jenkins-crumb"] == "crumb-value"
        assert post.content == b"BRANCH=main"


async def test_gitlab_ci_status_and_trigger() -> None:
    upstream = Upstream(
        {
            "/api/v4/projects/org/app/pipelines/9": lambda request: httpx.Response(
                200, json={"id": 9, "status": "success", "ref": "main", "web_url": "u"}
            ),
            "/api/v4/projects/org/app/pipeline": lambda request: httpx.Response(
                201, json={"id": 10, "status": "created", "ref": "main", "web_url": "u2"}
            ),
        }
    )
    connector = build_gitlab_ci_connector(
        base_url="https://gitlab.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        status = await _call(
            client, "argo", "ci.get_status", {"repo": "org/app", "pipeline_id": 9}
        )
        assert _ok(status)["status"] == "success"
        triggered = await _call(
            client,
            "argo",
            "ci.trigger_pipeline",
            {"repo": "org/app", "ref": "main", "variables": {"A": "1"}, "idempotency_key": "idem-ci-0001"},
            approval=True,
        )
        assert _ok(triggered)["id"] == 10
        body = json.loads(upstream.requests[-1].content)
        assert body["variables"] == [{"key": "A", "value": "1"}]


async def test_wiki_search_and_get_page_strips_markup() -> None:
    upstream = Upstream(
        {
            "/api/v1/search": lambda request: httpx.Response(
                200,
                json={"results": [{"id": "p1", "title": "Runbook", "snippet": "<b>restart</b>"}]},
            ),
            "/api/v1/pages/p1": lambda request: httpx.Response(
                200,
                json={
                    "id": "p1",
                    "title": "Runbook",
                    "content": "<script>alert(1)</script><p>restart the service</p>",
                },
            ),
        }
    )
    connector = build_knowledge_connector(
        base_url="https://wiki.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        search = await _call(client, "wiki", "wiki.search_pages", {"query": "restart"})
        assert _ok(search)["items"][0]["snippet"] == " restart "
        page = await _call(client, "wiki", "wiki.get_page", {"page_id": "p1"})
        payload = _ok(page)
        assert "restart the service" in payload["content"]
        assert "script" not in payload["content"]
        assert "alert" not in payload["content"]


async def test_storage_prefix_forced_traversal_blocked_and_roundtrip() -> None:
    stored: dict[str, bytes] = {}

    def put(request: httpx.Request) -> httpx.Response:
        stored[request.url.path] = request.content
        return httpx.Response(200, content=b"etag-1")

    def get(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stored.get(request.url.path, b"hello"))

    def listing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"contents": [{"key": "tenants/tenant-1/tasks/task-1/a.txt", "size": 5}]},
        )

    upstream = Upstream({"/tidal-artifacts/": put, "/tidal-artifacts": listing})
    connector = build_storage_connector(
        server_name="object-store",
        base_url="https://s3.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        denied = await _call(
            client,
            "object-store",
            "storage.put_object",
            {"key": "a.txt", "content": "hello", "idempotency_key": "idem-store-1"},
        )
        assert _err(denied)["code"] == "APPROVAL_REQUIRED"

        traversal = await _call(
            client,
            "object-store",
            "storage.put_object",
            {"key": "../escape", "content": "x", "idempotency_key": "idem-store-2"},
            approval=True,
        )
        assert _err(traversal)["code"] == "INVALID_ARGUMENT"
        assert upstream.requests == []

        written = await _call(
            client,
            "object-store",
            "storage.put_object",
            {"key": "a.txt", "content": "hello", "idempotency_key": "idem-store-3"},
            approval=True,
        )
        payload = _ok(written)
        assert payload["key"] == "tenants/tenant-1/tasks/task-1/a.txt"
        assert payload["uri"] == "s3://tidal-artifacts/tenants/tenant-1/tasks/task-1/a.txt"
        assert upstream.requests[-1].headers["authorization"] == "Bearer storage-secret"

        read = await _call(
            client,
            "object-store",
            "storage.get_object",
            {"key": "a.txt"},
        )
        assert _ok(read)["key"] == "tenants/tenant-1/tasks/task-1/a.txt"
        listed = await _call(client, "object-store", "storage.list_objects", {})
        assert _ok(listed)["prefix"] == "tenants/tenant-1/tasks/task-1"


async def test_file_space_prefix_binds_uid() -> None:
    upstream = Upstream(
        {"/tidal-artifacts/": lambda request: httpx.Response(200, content=b"etag")}
    )
    connector = build_storage_connector(
        server_name="file-space",
        base_url="https://files.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        body = _ok(
            await _call(
                client,
                "file-space",
                "files.put_file",
                {"key": "notes.md", "content": "x", "idempotency_key": "idem-file-1"},
                approval=True,
            )
        )
    assert body["key"] == "tenants/tenant-1/users/u-1/notes.md"


async def test_im_only_messages_the_owner() -> None:
    upstream = Upstream(
        {"/cgi-bin/message/send": lambda request: httpx.Response(200, json={"errcode": 0, "msgid": "m-1"})}
    )
    connector = build_im_connector(
        server_name="wecom",
        provider="wecom",
        base_url="https://qyapi.weixin.qq.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        denied = await _call(
            client,
            "wecom",
            "im.send_message",
            {"uid": "u-2", "text": "hello", "idempotency_key": "idem-im-0001"},
            approval=True,
        )
        assert _err(denied)["code"] == "RECEIVER_DENIED"
        group = await _call(
            client,
            "wecom",
            "im.send_message",
            {"uid": "u-1", "text": "hello", "chat_id": "g1", "idempotency_key": "idem-im-0002"},
            approval=True,
        )
        assert group["error"]["code"] == -32602
        sent = await _call(
            client,
            "wecom",
            "im.send_message",
            {"uid": "u-1", "text": "hello", "idempotency_key": "idem-im-0003"},
            approval=True,
        )
        payload = _ok(sent)
        assert payload["message_id"] == "m-1"
        request = upstream.requests[-1]
        assert request.url.params["access_token"] == "wecom-token"
        assert json.loads(request.content)["touser"] == "u-1"


async def test_im_denies_non_allowlisted_template() -> None:
    upstream = Upstream({})
    connector = build_im_connector(
        server_name="feishu",
        provider="feishu",
        base_url="https://open.feishu.cn",
        credentials=_provider(),
        transport=upstream.transport,
        templates={"nightly-done": "Nightly build finished"},
    )
    async with _client(connector) as client:
        body = await _call(
            client,
            "feishu",
            "im.send_message",
            {"uid": "u-1", "template_id": "unknown", "idempotency_key": "idem-im-0004"},
            approval=True,
        )
    assert _err(body)["code"] == "TEMPLATE_DENIED"


async def test_harbor_scan_summary() -> None:
    upstream = Upstream(
        {
            "/api/v2/projects": lambda request: httpx.Response(
                200, json=[{"project_id": 1, "name": "core", "public": False, "repo_count": 2}]
            ),
            "/api/v2/projects/core/repositories/app/artifacts/v1": lambda request: httpx.Response(
                200,
                json={
                    "digest": "sha256:abc",
                    "scan_overview": {
                        "application/vnd.security.vulnerability.report; version=1.1": {
                            "scan_status": "Success",
                            "severity": "High",
                            "summary": {"total": 5, "critical": 1, "high": 2, "medium": 2},
                            "scanner": {"name": "Trivy"},
                        }
                    },
                },
            ),
        }
    )
    connector = build_harbor_connector(
        base_url="https://harbor.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        projects = await _call(client, "harbor", "harbor.list_projects", {})
        assert _ok(projects)["items"][0]["name"] == "core"
        report = await _call(
            client,
            "harbor",
            "harbor.get_scan_report",
            {"project": "core", "repository": "app", "reference": "v1"},
        )
    payload = _ok(report)
    assert payload["scan"]["status"] == "Success"
    assert payload["scan"]["summary"]["critical"] == 1
    assert payload["scan"]["scanner"] == "Trivy"


async def test_audit_is_fail_closed_and_records_tool_identity() -> None:
    calls: list[httpx.Request] = []

    class FailingAudit:
        async def record(self, entry):  # noqa: ANN001
            raise RuntimeError("audit down")

    upstream = Upstream(
        {"/api/v4/projects": lambda request: (calls.append(request), httpx.Response(200, json=[]))[1]}
    )
    connector = _git(upstream, audit=FailingAudit())
    async with _client(connector) as client:
        body = await _call(client, "gitlab", "git.list_repos", {})
    assert _err(body)["code"] == "AUDIT_UNAVAILABLE"
    assert calls == []

    recorder = RecordingAuditSink()
    connector = _git(
        Upstream(
            {"/api/v4/projects": lambda request: httpx.Response(200, json=[])}
        ),
        audit=recorder,
    )
    async with _client(connector) as client:
        await _call(client, "gitlab", "git.list_repos", {})
    assert [entry["decision"] for entry in recorder.entries] == ["started", "allowed"]
    assert recorder.entries[0]["tool_uid"] == connector.tool_uid("git.list_repos")
    assert len(recorder.entries[0]["args_hash"]) == 64


async def test_credential_backend_failure_is_structured() -> None:
    provider = _provider()
    provider.down = True
    upstream = Upstream({})
    connector = _git(upstream)
    connector._provider = provider  # noqa: SLF001 - test fault injection
    async with _client(connector) as client:
        body = await _call(client, "gitlab", "git.list_repos", {})
    assert _err(body)["code"] == "CREDENTIAL_UNAVAILABLE"
    assert upstream.requests == []


async def test_tool_uid_pin_mismatch_is_rejected() -> None:
    upstream = Upstream({})
    connector = _git(upstream)
    async with _client(connector) as client:
        body = await _call(
            client,
            "gitlab",
            "git.list_repos",
            {},
            tool_uid_header="0" * 64,
        )
    assert body["error"]["code"] == -32004
    assert upstream.requests == []


@pytest.mark.parametrize(
    "base_url",
    ["ftp://example.com", "https://user:pass@example.com", "https://example.com#frag"],
)
def test_invalid_upstream_config_is_rejected(base_url: str) -> None:
    with pytest.raises(UpstreamFailure):
        build_git_connector(
            base_url=base_url,
            credentials=_provider(),
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        )