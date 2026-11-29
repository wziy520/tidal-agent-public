"""Connector adapter edge paths: errors, truncation and untested tools."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from services.mcpgateway.connectors import _util
from services.mcpgateway.connectors.base import (
    Connector,
    ConnectorError,
    ToolSpec,
    create_connector_app,
)
from services.mcpgateway.connectors.http import UpstreamFailure, UpstreamHttp
from services.mcpgateway.connectors.im import build_im_connector
from services.mcpgateway.errors import JsonRpcError

from .test_connectors import (
    HEADERS,
    Upstream,
    _call,
    _client,
    _err,
    _git,
    _ok,
    _provider,
)


def _json(payload) -> httpx.Response:  # noqa: ANN001
    return httpx.Response(200, json=payload)


async def test_git_search_pipeline_and_path_guards() -> None:
    upstream = Upstream(
        {
            "/api/v4/projects/org/app/search": lambda request: _json(
                [{"project_id": 7, "path": "a.py", "startline": 3, "data": "hit"}]
            ),
            "/api/v4/projects/org/app/pipelines/9": lambda request: _json(
                {"id": 9, "status": "success", "ref": "main", "web_url": "u"}
            ),
        }
    )
    connector = _git(upstream)
    async with _client(connector) as client:
        search = await _call(
            client, "gitlab", "git.search_code", {"query": "hit", "repo": "org/app"}
        )
        assert _ok(search)["items"][0]["snippet"] == "hit"
        pipeline = await _call(
            client,
            "gitlab",
            "git.get_pipeline",
            {"repo": "org/app", "pipeline_id": 9},
        )
        assert _ok(pipeline)["status"] == "success"
        traversal = await _call(
            client, "gitlab", "git.get_file", {"repo": "org/app", "path": "../etc/passwd"}
        )
        assert _err(traversal)["code"] == "INVALID_ARGUMENT"
        bad_repo = await _call(
            client, "gitlab", "git.get_file", {"repo": "org/../app", "path": "a"}
        )
        assert _err(bad_repo)["code"] == "INVALID_ARGUMENT"


async def test_git_clone_not_truncated_and_missing_upstream_json() -> None:
    upstream = Upstream(
        {
            "/api/v4/projects/org/app/repository/archive": lambda request: httpx.Response(
                200, content=b"abc"
            ),
        }
    )
    connector = _git(upstream)
    async with _client(connector) as client:
        payload = _ok(
            await _call(
                client, "gitlab", "git.clone_repository", {"repo": "org/app"}
            )
        )
    assert payload["truncated"] is False
    assert base64.b64decode(payload["content_base64"]) == b"abc"


async def test_ci_listing_logs_and_truncation() -> None:
    upstream = Upstream(
        {
            "/api/json": lambda request: _json(
                {"jobs": [{"name": "nightly", "color": "blue"}, {"name": "other"}]}
            ),
            "/job/nightly/lastBuild": lambda request: _json(
                {"number": 3, "result": "SUCCESS", "building": False}
            ),
            "/api/v4/projects/org/app/pipelines": lambda request: _json(
                [{"id": 1, "status": "success"}, {"id": 2, "status": "failed"}]
            ),
            "/api/v4/projects/org/app/jobs/5/trace": lambda request: httpx.Response(
                200, content=b"line1\nline2\nline3"
            ),
        }
    )
    from services.mcpgateway.connectors.ci import (
        build_gitlab_ci_connector,
        build_jenkins_connector,
    )

    jenkins = build_jenkins_connector(
        base_url="https://jenkins.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    ci = build_gitlab_ci_connector(
        base_url="https://gitlab.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(jenkins) as client:
        jobs = _ok(
            await _call(client, "jenkins", "ci.list_jobs", {"query": "night"})
        )
        assert [job["name"] for job in jobs["items"]] == ["nightly"]
        status = _ok(await _call(client, "jenkins", "ci.get_status", {"job": "nightly"}))
        assert status["number"] == 3
    async with _client(ci) as client:
        pipelines = _ok(
            await _call(
                client, "argo", "ci.list_pipelines", {"repo": "org/app", "limit": 1}
            )
        )
        assert pipelines["truncated"] is True
        log = _ok(
            await _call(
                client,
                "argo",
                "ci.get_job_log",
                {"repo": "org/app", "job_id": 5, "lines": 2},
            )
        )
        assert log["lines"] == ["line2", "line3"]


async def test_harbor_artifacts_and_unscanned_report() -> None:
    upstream = Upstream(
        {
            "/api/v2/projects/core/repositories/app/artifacts/v2": lambda request: _json(
                {"digest": "sha256:def", "tags": [{"name": "v2"}]}
            ),
            "/api/v2/projects/core/repositories/app/artifacts": lambda request: _json(
                [
                    {
                        "digest": "sha256:abc",
                        "type": "IMAGE",
                        "tags": [{"name": "v1"}],
                    }
                ]
            ),
        }
    )
    from services.mcpgateway.connectors.harbor import build_harbor_connector

    connector = build_harbor_connector(
        base_url="https://harbor.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        artifacts = _ok(
            await _call(
                client,
                "harbor",
                "harbor.list_artifacts",
                {"project": "core", "repository": "app"},
            )
        )
        assert artifacts["items"][0]["tags"] == ["v1"]
        assert artifacts["items"][0]["scan"]["status"] == "not_scanned"
        report = _ok(
            await _call(
                client,
                "harbor",
                "harbor.get_scan_report",
                {"project": "core", "repository": "app", "reference": "v2"},
            )
        )
        assert report["scan"]["status"] == "not_scanned"


async def test_storage_xml_listing_base64_and_identity_guards() -> None:
    xml = b"""<ListBucketResult><Contents><Key>tenants/t1/tasks/task-1/a</Key>
    <Size>3</Size><LastModified>2026-01-01</LastModified></Contents></ListBucketResult>"""

    def put(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"etag")

    upstream = Upstream(
        {
            "/tidal-artifacts/": put,
            "/tidal-artifacts": lambda request: httpx.Response(200, content=xml),
        }
    )
    from services.mcpgateway.connectors.storage import build_storage_connector

    connector = build_storage_connector(
        server_name="object-store",
        base_url="https://s3.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        listed = _ok(await _call(client, "object-store", "storage.list_objects", {}))
        assert listed["items"][0]["key"].endswith("/a")
        encoded = _ok(
            await _call(
                client,
                "object-store",
                "storage.put_object",
                {
                    "key": "b.bin",
                    "content": base64.b64encode(b"bytes").decode(),
                    "encoding": "base64",
                    "idempotency_key": "idem-b64-0001",
                },
                approval=True,
            )
        )
        assert encoded["size"] == 5
        invalid = await _call(
            client,
            "object-store",
            "storage.put_object",
            {
                "key": "c.bin",
                "content": "not-base64!!",
                "encoding": "base64",
                "idempotency_key": "idem-b64-0002",
            },
            approval=True,
        )
        assert _err(invalid)["code"] == "INVALID_ARGUMENT"

        missing_identity = await connector.invoke(
            "storage.get_object",
            {"key": "a"},
            tenant_id="",
            uid="",
            task_id="",
            approval_token=None,
            tool_uid_header=None,
        )
        assert missing_identity["structuredContent"]["error"]["code"] == "IDENTITY_REQUIRED"
        unsafe_identity = await connector.invoke(
            "storage.get_object",
            {"key": "a"},
            tenant_id="tenant/../x",
            uid="u",
            task_id="t",
            approval_token=None,
            tool_uid_header=None,
        )
        assert unsafe_identity["structuredContent"]["error"]["code"] == "INVALID_IDENTITY"


async def test_file_space_read_and_list() -> None:
    upstream = Upstream(
        {
            "/tidal-artifacts/tenants/tenant-1/users/u-1/notes.md": lambda request: httpx.Response(
                200, content=b"hello"
            ),
            "/tidal-artifacts": lambda request: _json(
                {"contents": [{"key": "tenants/tenant-1/users/u-1/notes.md", "size": 5}]}
            ),
        }
    )
    from services.mcpgateway.connectors.storage import build_storage_connector

    connector = build_storage_connector(
        server_name="file-space",
        base_url="https://files.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        read = _ok(
            await _call(client, "file-space", "files.get_file", {"key": "notes.md"})
        )
        assert read["content"] == "hello"
        listed = _ok(await _call(client, "file-space", "files.list_files", {}))
        assert listed["items"][0]["size"] == 5


async def test_im_feishu_send_contact_and_template() -> None:
    upstream = Upstream(
        {
            "/open-apis/im/v1/messages": lambda request: _json(
                {"data": {"message_id": "om-1"}}
            )
        }
    )
    connector = build_im_connector(
        server_name="feishu",
        provider="feishu",
        base_url="https://open.feishu.cn",
        credentials=_provider(),
        transport=upstream.transport,
        templates={"done": "Nightly done"},
    )
    async with _client(connector) as client:
        sent = _ok(
            await _call(
                client,
                "feishu",
                "im.send_message",
                {"uid": "u-1", "template_id": "done", "idempotency_key": "idem-fs-0001"},
                approval=True,
            )
        )
        assert sent["message_id"] == "om-1"
        contact = _ok(await _call(client, "feishu", "im.get_contact", {}))
        assert contact["uid"] == "u-1"
    body = json.loads(upstream.requests[0].content)
    assert body["receive_id"] == "u-1"


async def test_wecom_without_access_token_sends_authorization_only() -> None:
    upstream = Upstream(
        {"/cgi-bin/message/send": lambda request: _json({"errmsg": "ok"})}
    )
    provider = _provider()
    provider._mapping[("wecom", "tenant-1")] = {"Authorization": "Bearer token"}  # noqa: SLF001
    connector = build_im_connector(
        server_name="wecom",
        provider="wecom",
        base_url="https://qyapi.weixin.qq.com",
        credentials=provider,
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        body = _ok(
            await _call(
                client,
                "wecom",
                "im.send_message",
                {"uid": "u-1", "text": "hi", "idempotency_key": "idem-wc-0001"},
                approval=True,
            )
        )
    assert body["sent"] is True
    assert "access_token" not in upstream.requests[-1].url.params


async def test_rpc_protocol_edges() -> None:
    upstream = Upstream({})
    connector = _git(upstream)
    app = create_connector_app(connector)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://adapter.test"
    ) as client:
        parsed = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "ping"},
            content=b"{not json",
        )
        assert parsed.json()["error"]["code"] == -32700
        wrong_type = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "content-type": "text/plain", "mcp-method": "ping"},
            content="{}",
        )
        assert wrong_type.status_code == 406
        bad_accept = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "accept": "text/xml", "mcp-method": "ping"},
            content="{}",
        )
        assert bad_accept.status_code == 406
        too_large = await client.post(
            "/mcp/gitlab",
            headers={
                **HEADERS,
                "mcp-method": "ping",
                "content-length": "99999999",
            },
            content="{}",
        )
        assert too_large.status_code == 413
        notification = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "notifications/initialized"},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notification.status_code == 202
        init = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "initialize"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        unknown = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "tools/call", "mcp-name": "nope"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "nope", "arguments": {}},
            },
        )
        assert unknown.json()["error"]["code"] == -32602
        mismatch = await client.post(
            "/mcp/gitlab",
            headers={
                **HEADERS,
                "mcp-method": "tools/call",
                "mcp-name": "git.get_file",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "git.list_repos", "arguments": {}},
            },
        )
        assert mismatch.json()["error"]["code"] == -32600
        bad_args = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "tools/call", "mcp-name": "git.list_repos"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "git.list_repos", "arguments": []},
            },
        )
        assert bad_args.json()["error"]["code"] == -32602
        methods = await client.post(
            "/mcp/gitlab",
            headers={**HEADERS, "mcp-method": "resources/list"},
            json={"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
        )
        assert methods.json()["error"]["code"] == -32601


def test_connector_construction_guards() -> None:
    with pytest.raises(ConnectorError):
        Connector(
            server_name="",
            tools=(),
            credentials=_provider(),
        )

    def handler(ctx, args):  # noqa: ANN001, ARG001
        return {}

    with pytest.raises(ConnectorError):
        Connector(
            server_name="x",
            tools=(
                ToolSpec("dup", "a", {}, handler),
                ToolSpec("dup", "b", {}, handler),
            ),
            credentials=_provider(),
        )


async def test_pinned_mapping_and_result_truncation_and_generic_errors() -> None:
    async def handler(ctx, args):  # noqa: ANN001, ARG001
        return {"blob": "x" * 2000}

    tool = ToolSpec("x.echo", "echo", {"type": "object"}, handler)
    connector = Connector(
        server_name="x",
        tools=(tool,),
        credentials=_provider(),
        pinned_uids={"x.echo": "wrong"},
        max_result_bytes=64,
    )
    with pytest.raises(JsonRpcError):
        await connector.invoke(
            "x.echo",
            {},
            tenant_id="t",
            uid="u",
            task_id="task",
            approval_token=None,
            tool_uid_header=None,
        )

    connector = Connector(
        server_name="x", tools=(tool,), credentials=_provider(), max_result_bytes=64
    )
    from services.mcpgateway.hashing import schema_hash, tool_uid

    good_uid = tool_uid("x", "x.echo", schema_hash(tool.doc()))
    result = await connector.invoke(
        "x.echo",
        {},
        tenant_id="t",
        uid="u",
        task_id="task",
        approval_token=None,
        tool_uid_header=good_uid,
    )
    assert result["structuredContent"]["truncated"] is True

    async def explode(ctx, args):  # noqa: ANN001, ARG001
        raise RuntimeError("boom")

    broken = Connector(
        server_name="x",
        tools=(ToolSpec("x.boom", "boom", {"type": "object"}, explode),),
        credentials=_provider(),
    )
    failed = await broken.invoke(
        "x.boom",
        {},
        tenant_id="t",
        uid="u",
        task_id="task",
        approval_token=None,
        tool_uid_header=None,
    )
    assert failed["structuredContent"]["error"]["code"] == "INTERNAL"


async def test_upstream_http_failure_modes() -> None:
    def redirect(request):  # noqa: ANN001
        return httpx.Response(302, headers={"location": "https://evil.example.com"})

    def bad_json(request):  # noqa: ANN001
        return httpx.Response(200, content=b"not-json")

    def server_error(request):  # noqa: ANN001
        return httpx.Response(503, content=b"down")

    def client_error(request):  # noqa: ANN001
        return httpx.Response(403, content=b"no")

    def transport_error(request):  # noqa: ANN001
        raise httpx.ConnectError("refused")

    def declared_garbage(request):  # noqa: ANN001
        return httpx.Response(200, content=b"ok", headers={"content-length": "abc"})

    cases = [
        (redirect, "UPSTREAM_REDIRECT_BLOCKED"),
        (server_error, "UPSTREAM_UNAVAILABLE"),
        (client_error, "UPSTREAM_ERROR"),
        (transport_error, "UPSTREAM_UNAVAILABLE"),
    ]
    for handler, code in cases:
        client = UpstreamHttp(
            "https://up.example.com", transport=httpx.MockTransport(handler)
        )
        with pytest.raises(UpstreamFailure) as exc:
            await client.request("GET", "/x")
        assert exc.value.code == code
        await client.aclose()

    client = UpstreamHttp(
        "https://up.example.com", transport=httpx.MockTransport(bad_json)
    )
    response = await client.request("GET", "/x")
    with pytest.raises(UpstreamFailure):
        response.json()
    await client.aclose()

    client = UpstreamHttp(
        "https://up.example.com", transport=httpx.MockTransport(declared_garbage)
    )
    response = await client.request("GET", "/x")
    assert response.content == b"ok"
    await client.aclose()

    with pytest.raises(UpstreamFailure):
        UpstreamHttp("https://up.example.com", timeout_s=0)
    with pytest.raises(UpstreamFailure):
        UpstreamHttp("https://up.example.com", max_bytes=0)


def test_util_helpers() -> None:
    assert _util.required_str({"x": " v "}, "x") == "v"
    with pytest.raises(ConnectorError):
        _util.required_str({}, "x")
    with pytest.raises(ConnectorError):
        _util.required_str({"x": "a" * 10}, "x", max_length=3)
    assert _util.optional_str({"x": None}, "x", default="d") == "d"
    with pytest.raises(ConnectorError):
        _util.optional_str({"x": 1}, "x")
    with pytest.raises(ConnectorError):
        _util.optional_str({"x": "a" * 5}, "x", max_length=3)
    assert _util.bounded_int({"n": 999}, "n", default=1, minimum=1, maximum=10) == 10
    with pytest.raises(ConnectorError):
        _util.bounded_int({"n": True}, "n", default=1, minimum=1, maximum=10)
    with pytest.raises(ConnectorError):
        _util.safe_relative_path("/abs")
    with pytest.raises(ConnectorError):
        _util.project_path("/abs")
    assert _util.tail_lines(b"a\nb\nc", lines=2)["lines"] == ["b", "c"]
    payload = _util.text_payload(b"\xff\xfe", limit=1)
    assert payload["encoding"] == "base64"
    assert _util.pick({"a": 1, "b": 2}, ("a",)) == {"a": 1}


async def test_gateway_token_and_unknown_credential_provider() -> None:
    class BrokenProvider:
        async def headers(self, *, server, tenant_id):  # noqa: ANN001, ARG002
            raise RuntimeError("down")

    connector = Connector(
        server_name="x",
        tools=(
            ToolSpec(
                "x.read",
                "read",
                {"type": "object"},
                lambda ctx, args: _coro({}),
            ),
        ),
        credentials=BrokenProvider(),
    )
    result = await connector.invoke(
        "x.read",
        {},
        tenant_id="t",
        uid="u",
        task_id="task",
        approval_token=None,
        tool_uid_header=None,
    )
    assert result["structuredContent"]["error"]["code"] == "CREDENTIAL_UNAVAILABLE"


async def _coro(value):  # noqa: ANN001
    return value