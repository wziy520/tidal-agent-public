"""T7: git push proxy - fast-forward, MR fallback, no force, scope checks."""

from __future__ import annotations

import json

import httpx
import pytest

from services.distributor.gitproxy import GitPushProxy, HttpGitHost, PushOutcome
from tidal.distribution import DistributionTarget
from tidal.errors import ForbiddenError, UpstreamError, ValidationError


def target(**overrides) -> DistributionTarget:
    data = {
        "kind": "git_push",
        "host": "git.example.com",
        "repo": "org/repo",
        "branch": "feature/x",
    }
    data.update(overrides)
    return DistributionTarget(**data)


def scope(**overrides) -> dict:
    data = {"repo": "org/repo", "branch": "feature/*"}
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_successful_fast_forward_push(stack):
    task = await stack.add_task()
    proxy = GitPushProxy(stack.git, stack.results)
    outcome = await proxy.execute(
        task=task, target=target(), credential_scope=scope(), secret=bytearray(b"pat")
    )
    assert outcome.pushed and outcome.commit_sha == "new-sha"
    kinds = [call[0] for call in stack.git.calls]
    assert kinds == ["head", "push"]
    assert stack.git.calls[1][3] == "base-sha"


@pytest.mark.asyncio
async def test_edited_adoption_pushes_the_reviewer_revision(stack):
    task = await stack.add_task()
    edited = b"diff --git a/x b/x\n+reviewed\n"
    edited_task = task.model_copy(
        update={"params": {**task.params, "edited_artifact": edited.decode()}}
    )
    proxy = GitPushProxy(stack.git, stack.results)
    await proxy.execute(
        task=edited_task,
        target=target(),
        credential_scope=scope(),
        secret=bytearray(b"pat"),
    )
    push = next(call for call in stack.git.calls if call[0] == "push")
    assert push[4] == edited


@pytest.mark.asyncio
async def test_non_fast_forward_creates_merge_request(stack):
    stack.git.conflict = True
    task = await stack.add_task()
    proxy = GitPushProxy(stack.git, stack.results)
    outcome = await proxy.execute(
        task=task, target=target(), credential_scope=scope(), secret=bytearray(b"pat")
    )
    assert outcome.conflict and outcome.mr_url.endswith("/1")
    mr_calls = [call for call in stack.git.calls if call[0] == "mr"]
    assert len(mr_calls) == 1
    assert mr_calls[0][2] == f"tidal/{task.id[:8]}"
    assert mr_calls[0][3] == "feature/x"


@pytest.mark.asyncio
async def test_non_fast_forward_without_mr_does_not_create_one(stack):
    stack.git.conflict = True
    task = await stack.add_task()
    proxy = GitPushProxy(stack.git, stack.results)
    outcome = await proxy.execute(
        task=task,
        target=target(create_mr=False),
        credential_scope=scope(),
        secret=bytearray(b"pat"),
    )
    assert outcome.conflict and outcome.mr_url is None
    assert not [call for call in stack.git.calls if call[0] == "mr"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_scope",
    [
        {"repo": "org/other", "branch": "feature/*"},
        {"repo": "org/repo", "branch": "main"},
        {"repo": "org/repo"},
    ],
)
async def test_scope_violation_fails_before_any_host_call(stack, bad_scope):
    task = await stack.add_task()
    proxy = GitPushProxy(stack.git, stack.results)
    with pytest.raises(ForbiddenError):
        await proxy.execute(
            task=task, target=target(), credential_scope=bad_scope, secret=bytearray(b"p")
        )
    assert stack.git.calls == []


@pytest.mark.asyncio
async def test_missing_result_fails_before_any_host_call(stack):
    task = await stack.add_task(result_uri=None)
    proxy = GitPushProxy(stack.git, stack.results)
    with pytest.raises(ValidationError):
        await proxy.execute(
            task=task, target=target(), credential_scope=scope(), secret=bytearray(b"p")
        )
    assert stack.git.calls == []


def _host(handler, base_url="https://git.example.com"):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)
    return HttpGitHost(base_url, client=client)


@pytest.mark.asyncio
async def test_http_git_host_head_and_push_never_send_force():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"head_sha": "abc"})
        return httpx.Response(200, json={"commit_sha": "def"})

    host = _host(handler)
    assert await host.head(repo="org/repo", branch="feature/x", secret=b"pat") == "abc"
    outcome = await host.push(
        repo="org/repo",
        branch="feature/x",
        base_sha="abc",
        patch=b"diff",
        secret=b"pat",
    )
    assert outcome.pushed and outcome.commit_sha == "def"
    assert seen[0].headers["authorization"] == "Bearer pat"
    body = json.loads(seen[1].content)
    assert body == {
        "branch": "feature/x",
        "base_sha": "abc",
        "patch_b64": "ZGlmZg==",
    }
    assert "force" not in body


@pytest.mark.asyncio
async def test_http_git_host_maps_404_409_and_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/pushes"):
            if request.content and b"conflict" in request.content:
                return httpx.Response(409, json={"conflict": True})
            return httpx.Response(409, json={"conflict": True})
        return httpx.Response(500)

    host = _host(handler, base_url="https://git.example.com")
    assert await host.head(repo="org/repo", branch="feature/x", secret=b"pat") is None
    conflict = await host.push(
        repo="org/repo", branch="feature/x", base_sha=None, patch=b"diff", secret=b"pat"
    )
    assert conflict.conflict and not conflict.pushed

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal detail")

    bad = _host(failing)
    with pytest.raises(UpstreamError):
        await bad.push(
            repo="org/repo", branch="feature/x", base_sha="a", patch=b"d", secret=b"p"
        )
    with pytest.raises(UpstreamError):
        await bad.head(repo="org/repo", branch="feature/x", secret=b"p")


@pytest.mark.asyncio
async def test_http_git_host_creates_merge_request():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"web_url": "https://git.example.com/mr/7"})

    host = _host(handler)
    url = await host.create_merge_request(
        repo="org/repo",
        source_branch="tidal/abc",
        target_branch="feature/x",
        title="TidalAgent changes",
        patch=b"diff",
        secret=b"pat",
    )
    assert url.endswith("/mr/7")
    body = json.loads(seen[0].content)
    assert body["source_branch"] == "tidal/abc"
    assert body["target_branch"] == "feature/x"
    assert "force" not in body


@pytest.mark.asyncio
async def test_http_git_host_rejects_non_utf8_secret():
    host = _host(lambda request: httpx.Response(200, json={}))
    with pytest.raises(ValidationError):
        await host.head(repo="org/repo", branch="main", secret=b"\xff\xfe")


@pytest.mark.asyncio
async def test_push_outcome_defaults():
    outcome = PushOutcome(pushed=False)
    assert outcome.commit_sha is None and not outcome.conflict and outcome.mr_url is None