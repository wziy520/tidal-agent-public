"""Shared constants, fakes and factories for mcp-gateway unit tests."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt

SECRET = "mcp-unit-test-secret"
AUDIENCE = "mcp-gateway"
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
PUBLIC_IP = "93.184.216.34"
INTERNAL_GIT_IP = "10.20.30.40"

TOOLS = [
    {
        "name": "search",
        "description": "Search repositories",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
    },
    {
        "name": "create_issue",
        "description": "Create an issue",
        "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
    },
]


def make_token(
    *,
    sub: str = "u-1",
    tenant: str = "tenant-1",
    role: str | None = "employee",
    scopes: list[str] | str | None = None,
    task: str | None = "task-1",
    audience: str = AUDIENCE,
    # Tokens are often built at collection time; the suite can run for many
  # minutes under load, so the default must outlive a full run.
  expires_in: int = 3600,
    secret: str = SECRET,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "tidal:tenant": tenant,
        "exp": now + expires_in,
        "iat": now,
        "aud": audience,
    }
    if role is not None:
        claims["tidal:role"] = role
    if scopes is not None:
        claims["tidal:scopes"] = scopes
    if task is not None:
        claims["tidal:task"] = task
    return jwt.encode(claims, secret, algorithm="HS256")


class RecordingMetrics:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def _record(self, name: str, *args, **kwargs) -> None:
        self.calls.append((name, args, kwargs))

    def __getattr__(self, name: str):
        def _noop(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
            self._record(name, *args, **kwargs)

        return _noop


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def public_resolver():
    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001
        return [PUBLIC_IP]

    return resolve


def internal_resolver(mapping: dict[str, list[str]] | None = None):
    data = mapping or {}

    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001
        return data.get(host, [PUBLIC_IP])

    return resolve


def principal(tenant: str = "tenant-1", **overrides):
    from services.mcpgateway.auth import HmacKeyProvider, principal_from_token

    token = make_token(tenant=tenant, **overrides)
    return principal_from_token(
        token, key_provider=HmacKeyProvider(SECRET), audience=AUDIENCE
    )


def approval_token(
    *,
    tool_uid: str,
    arguments: dict,
    level: int = 2,
    approvers: list[str] | None = None,
    expires_in: int = 120,
    secret: str = SECRET,
    audience: str = AUDIENCE,
) -> str:
    from services.mcpgateway.hashing import args_hash

    claims = {
        "sub": "u-1",
        "tool_uid": tool_uid,
        "args_hash": args_hash(arguments),
        "level": level,
        "aud": audience,
        "exp": int(time.time()) + expires_in,
    }
    if approvers is not None:
        claims["approvers"] = approvers
    return jwt.encode(claims, secret, algorithm="HS256")


def default_handler(calls: list[dict], tools: list[dict] | None = None):
    async def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        calls.append(
            {"method": data.get("method"), "headers": dict(request.headers), "body": data}
        )
        if data.get("method") == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": data.get("id"),
                      "result": {"tools": tools or TOOLS}},
            )
        tool = data.get("params", {}).get("name")
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": data.get("id"),
                "result": {
                    "content": [{"type": "text", "text": f"output of {tool}"}],
                    "structuredContent": {"tool": tool},
                },
            },
        )

    return handler