"""Error paths for JIT minter adapters."""

from __future__ import annotations

import httpx
import pytest

from services.distributor.jit import (
    GitLabProjectTokenMinter,
    OAuth2TokenExchangeMinter,
)
from tidal.errors import UpstreamError, ValidationError


def raising_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    return httpx.MockTransport(handler)


def test_oauth2_rejects_invalid_endpoint():
    with pytest.raises(ValidationError):
        OAuth2TokenExchangeMinter(
            token_endpoint="ftp://idp/token", client_id="c", client_secret="s"
        )


@pytest.mark.asyncio
async def test_oauth2_transport_and_payload_errors():
    transport_minter = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        transport=raising_transport(),
    )
    with pytest.raises(UpstreamError):
        await transport_minter.exchange(host="h", scope={}, secret=b"x", ttl_s=60)

    invalid_json = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="nope")),
    )
    with pytest.raises(UpstreamError):
        await invalid_json.exchange(host="h", scope={}, secret=b"x", ttl_s=60)

    missing_token = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    with pytest.raises(UpstreamError):
        await missing_token.exchange(host="h", scope={}, secret=b"x", ttl_s=60)


@pytest.mark.asyncio
async def test_oauth2_secret_validation_and_revoke_paths():
    minter = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    with pytest.raises(ValidationError):
        await minter.exchange(host="h", scope={}, secret="text", ttl_s=60)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await minter.exchange(host="h", scope={}, secret=b"\xff", ttl_s=60)
    await minter.revoke("token")  # no revocation endpoint configured

    failing = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        revocation_endpoint="https://idp.example.com/revoke",
        transport=raising_transport(),
    )
    with pytest.raises(UpstreamError):
        await failing.revoke("token")

    rejected = OAuth2TokenExchangeMinter(
        token_endpoint="https://idp.example.com/token",
        client_id="c",
        client_secret="s",
        revocation_endpoint="https://idp.example.com/revoke",
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    with pytest.raises(UpstreamError):
        await rejected.revoke("token")


@pytest.mark.asyncio
async def test_gitlab_validation_and_error_paths():
    minter = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    with pytest.raises(UpstreamError):
        await minter.exchange(host="h", scope={}, secret=b"x", ttl_s=60)
    with pytest.raises(UpstreamError):
        await minter.exchange(
            host="h", scope={"repo": "org/repo"}, secret=b"x", ttl_s=60
        )
    with pytest.raises(UpstreamError):
        await minter.exchange(
            host="h",
            scope={"repo": "org/repo", "scopes": "read"},
            secret=b"x",
            ttl_s=60,
        )
    with pytest.raises(UpstreamError):
        await minter.exchange(
            host="h",
            scope={"repo": "org/repo", "scopes": ["read"]},
            secret=b"x",
            ttl_s=60,
        )
    with pytest.raises(ValidationError):
        await minter.exchange(
            host="h",
            scope={"repo": "org/repo", "scopes": ["read"]},
            secret="text",  # type: ignore[arg-type]
            ttl_s=60,
        )


@pytest.mark.asyncio
async def test_gitlab_transport_and_missing_token_errors():
    transport_minter = GitLabProjectTokenMinter(
        base_url="https://git.example.com", transport=raising_transport()
    )
    with pytest.raises(UpstreamError):
        await transport_minter.exchange(
            host="h",
            scope={"repo": "org/repo", "scopes": ["read"]},
            secret=b"x",
            ttl_s=60,
        )
    invalid_json = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="no")),
    )
    with pytest.raises(UpstreamError):
        await invalid_json.exchange(
            host="h",
            scope={"repo": "org/repo", "scopes": ["read"]},
            secret=b"x",
            ttl_s=60,
        )


@pytest.mark.asyncio
async def test_gitlab_revoke_unknown_and_failure():
    minter = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    await minter.revoke("never-minted")

    failing = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(201, json={"id": 1, "token": "tok"})
            if request.method == "POST"
            else httpx.Response(500)
        ),
    )
    await failing.exchange(
        host="h",
        scope={"repo": "org/repo", "scopes": ["read"]},
        secret=b"x",
        ttl_s=60,
    )
    with pytest.raises(UpstreamError):
        await failing.revoke("tok")

    transport_failing = GitLabProjectTokenMinter(
        base_url="https://git.example.com",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(201, json={"id": 1, "token": "tok"})
        ),
    )
    await transport_failing.exchange(
        host="h",
        scope={"repo": "org/repo", "scopes": ["read"]},
        secret=b"x",
        ttl_s=60,
    )
    transport_failing._client = httpx.AsyncClient(transport=raising_transport())
    with pytest.raises(UpstreamError):
        await transport_failing.revoke("tok")