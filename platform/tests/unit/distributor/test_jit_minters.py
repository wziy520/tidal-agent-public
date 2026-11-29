"""JIT token minter adapters (RFC 8693 exchange and GitLab project token)."""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from services.distributor.jit import (
    GitLabProjectTokenMinter,
    OAuth2TokenExchangeMinter,
    scope_to_string,
)
from tidal.errors import UpstreamError

RFC8693 = "urn:ietf:params:oauth:grant-type:token-exchange"


@pytest.mark.asyncio
async def test_oauth2_token_exchange_request_and_response():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": "short-lived"})

    minter = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/oauth2/token",
        client_id="tidal-distributor",
        client_secret="client-secret",
        transport=httpx.MockTransport(handler),
    )
    token = await minter.exchange(
        host="git.example.com",
        scope={"repo": "org/repo", "scopes": ["read_repository"]},
        secret=bytearray(b"user-pat"),
        ttl_s=300,
    )
    assert token == "short-lived"
    form = parse_qs(seen[0].content.decode())
    assert form["grant_type"] == [RFC8693]
    assert form["subject_token"] == ["user-pat"]
    assert form["scope"] == ["read_repository"]
    assert form["expires_in"] == ["300"]
    assert form["audience"] == ["git.example.com"]
    assert seen[0].headers["authorization"].startswith("Basic ")


@pytest.mark.asyncio
async def test_oauth2_exchange_failure_is_upstream_error():
    minter = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/oauth2/token",
        client_id="cid",
        client_secret="secret",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(400, json={"error": "invalid_grant"})
        ),
    )
    with pytest.raises(UpstreamError):
        await minter.exchange(host="git.example.com", scope={}, secret=b"x", ttl_s=60)


@pytest.mark.asyncio
async def test_oauth2_revoke_uses_revocation_endpoint():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    minter = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/oauth2/token",
        client_id="cid",
        client_secret="secret",
        revocation_endpoint="https://idp.example.com/oauth2/revoke",
        transport=httpx.MockTransport(handler),
    )
    await minter.revoke("token-1")
    assert seen[0].url.path == "/oauth2/revoke"
    assert b"token=token-1" in seen[0].content


@pytest.mark.asyncio
async def test_gitlab_project_token_create_and_revoke():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 7, "token": "glpat-new"})
        return httpx.Response(204)

    minter = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(handler),
        clock=lambda: __import__("datetime").datetime(
            2026, 11, 22, 12, 0, tzinfo=__import__("datetime").UTC
        ),
    )
    token = await minter.exchange(
        host="git.example.com",
        scope={"repo": "org/repo", "scopes": ["read_repository", "write_repository"]},
        secret=bytearray(b"user-pat"),
        ttl_s=600,
    )
    assert token == "glpat-new"
    create = seen[0]
    assert create.url.raw_path == b"/api/v4/projects/org%2Frepo/access_tokens"
    assert create.headers["private-token"] == "user-pat"
    body = json.loads(create.content)
    assert body["scopes"] == ["read_repository", "write_repository"]
    assert body["expires_at"] == "2026-11-22"

    await minter.revoke("glpat-new")
    assert seen[1].method == "DELETE"
    assert seen[1].url.raw_path == b"/api/v4/projects/org%2Frepo/access_tokens/7"


@pytest.mark.asyncio
async def test_gitlab_exchange_failure_and_missing_repo():
    minter = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(lambda request: httpx.Response(403)),
    )
    with pytest.raises(UpstreamError):
        await minter.exchange(
            host="git.example.com", scope={"repo": "org/repo"}, secret=b"x", ttl_s=60
        )
    with pytest.raises(UpstreamError):
        await minter.exchange(host="git.example.com", scope={}, secret=b"x", ttl_s=60)


def test_scope_to_string():
    assert scope_to_string({"scopes": ["a", "b"]}) == "a b"
    assert scope_to_string({"scope": "read"}) == "read"
    assert scope_to_string({}) == ""
    assert scope_to_string({"scopes": "bad"}) == ""