#!/usr/bin/env python
"""Minimal TidalAgent SDK example (PAT-authenticated).

Flow: create a PAT -> submit a task (with an MCP tool selection) -> poll to a
terminal state -> read the artifact URI -> list distribution records.

Mock mode runs the real API server in-process with memory stores::

    python scripts/sdk_example.py --mock

Live mode talks to a running apiserver.  Pass an existing PAT or a dev uid::

    python scripts/sdk_example.py --base-url http://localhost:8000 --token pat_...
    python scripts/sdk_example.py --base-url http://localhost:8000 --uid demo
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORM = REPO_ROOT / "platform"
sys.path.insert(0, str(PLATFORM))

import httpx

PAT_SCOPES = [
    "tasks:read",
    "tasks:write",
    "credentials:write",
    "mcp:configure",
]
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}
MOCK_SECRET = "sdk-example-secret-0123456789abcdef"
MOCK_VAULT_KEY = base64.b64encode(b"\x44" * 32).decode()


class SdkError(RuntimeError):
    pass


class TidalClient:
    """Small PAT-authenticated client for the documented REST endpoints."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        token: str | None = None,
    ) -> None:
        self._http = http
        self._token = token

    def set_token(self, token: str) -> None:
        self._token = token

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        headers.update(extra or {})
        return headers

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._http.request(
            method, path, headers=self._headers(kwargs.pop("headers", None)), **kwargs
        )
        payload = response.json()
        if response.status_code >= 400 or not payload.get("success", False):
            error = payload.get("error") or {"code": "HTTP_ERROR"}
            raise SdkError(f"{method} {path} failed: {error}")
        return payload.get("data")

    async def dev_token(self, uid: str, role: str = "employee") -> str:
        response = await self._http.post(
            "/api/v1/auth/dev-token", json={"uid": uid, "role": role}
        )
        payload = response.json()
        if response.status_code >= 400:
            raise SdkError(f"dev login failed: {payload}")
        return payload["data"]["token"]

    async def create_pat(
        self, name: str = "sdk-example", expires_in_days: int = 7
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/pats",
            json={"name": name, "scopes": PAT_SCOPES, "expires_in_days": expires_in_days},
        )

    async def register_mcp_credential(self, host: str = "mcp.example.com") -> dict:
        return await self._request(
            "POST",
            "/api/v1/credentials",
            json={
                "purpose": "mcp",
                "host": host,
                "scope": {"server_name": "gitlab"},
                "secret": "sdk-demo-secret",
                "ttl_s": 3600,
            },
        )

    async def configure_connector(
        self,
        connector_id: str = "A01",
        credential_id: str | None = None,
        allowed_tools: list[str] | None = None,
    ) -> dict:
        return await self._request(
            "POST",
            "/api/v1/mcp/my-connectors",
            json={
                "connector_id": connector_id,
                "credential_id": credential_id,
                "allowed_tools": allowed_tools or ["list_repos"],
                "defaults": {"ref": "main"},
            },
        )

    async def submit_task(self, *, with_mcp_tool: bool = True) -> dict:
        params: dict[str, Any] = {
            "repo_url": "https://github.com/example/repo",
            "instruction": "make the flaky test deterministic",
        }
        if with_mcp_tool:
            params["mcp_tools"] = [
                {
                    "connector_id": "A01",
                    "tool": "list_repos",
                    "args": {"visibility": "private"},
                }
            ]
        return await self._request(
            "POST",
            "/api/v1/tasks",
            json={"task_type": "code_dev", "title": "SDK demo", "params": params},
            headers={"Idempotency-Key": f"sdk-{uuid.uuid4().hex[:12]}"},
        )

    async def get_task(self, task_id: str) -> dict:
        return await self._request("GET", f"/api/v1/tasks/{task_id}")

    async def wait_for_terminal(
        self, task_id: str, *, timeout_s: float = 10.0, interval_s: float = 0.1
    ) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            task = await self.get_task(task_id)
            if task["state"] in TERMINAL:
                return task
            if asyncio.get_running_loop().time() >= deadline:
                raise SdkError(f"task {task_id} did not finish within {timeout_s}s")
            await asyncio.sleep(interval_s)

    async def list_distributions(self, task_id: str) -> list[dict]:
        return await self._request("GET", f"/api/v1/tasks/{task_id}/distributions")


class _FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now


async def _mock_transport():
    """Build an in-process stack and return ``(transport, bundle)``."""

    import structlog
    from services.apiserver.app import create_app
    from services.apiserver.repository.memory import memory_bundle
    from services.apiserver.settings import APISettings

    # Keep stdout machine-readable: access logs go to stderr in mock mode.
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr)
    )
    settings = APISettings(
        dev_auth=True,
        dev_auth_secret=MOCK_SECRET,
        # The in-process demo has no org directory; enforce remains the
        # production default (Helm TIDAL_POLICY_MODE=enforce).
        policy_mode="shadow",
        seed_templates=False,
        submit_rate_per_min=1000,
        max_queue_depth_per_tenant=1000,
        vault_master_key_ref=MOCK_VAULT_KEY,
        credential_allowed_hosts=["mcp.example.com"],
        vault_platform_admins=["demo"],
    )
    bundle = memory_bundle(clock=_FixedClock().now)
    app = create_app(settings, bundle)
    return httpx.ASGITransport(app=app, raise_app_exceptions=False), bundle


async def _finish_mock_task(bundle, task_id: str) -> None:
    """Drive the queued task to SUCCEEDED with an artifact URI."""

    from tidal.distribution import DistributionRecord, DistributionTarget
    from tidal.statemachine import TaskState

    clock = bundle.clock
    task = await bundle.tasks.get(task_id)
    if task is None:
        return
    for state in (TaskState.ADMITTED, TaskState.RUNNING):
        task, _event = task.transition(state, clock(), reason="sdk-mock")
        await bundle.tasks.save(task)
    task, _event = task.transition(
        TaskState.SUCCEEDED, clock(), reason="sdk-mock", actor="sdk"
    )
    task = task.model_copy(
        update={
            "result_uri": (
                f"s3://tidal-artifacts/{task.tenant_id}/{task.id}/result.tar.gz"
            )
        }
    )
    await bundle.tasks.save(task)
    record = DistributionRecord(
        id=uuid.uuid4().hex,
        task_id=task_id,
        owner_uid=task.owner_uid,
        target=DistributionTarget(kind="console"),
        state="delivered",
        result_ref=f"console://{task.id}",
        created_at=clock(),
        updated_at=clock(),
    )
    if bundle.distributions is not None:
        await bundle.distributions.save(record)


def _mask(token: str) -> str:
    return f"{token[:10]}...{token[-4:]}" if len(token) > 16 else "***"


async def run(args: argparse.Namespace) -> dict[str, Any]:
    bundle = None
    client_kwargs: dict[str, Any] = {"base_url": args.base_url}
    if args.mock:
        transport, bundle = await _mock_transport()
        client_kwargs["transport"] = transport
    async with httpx.AsyncClient(**client_kwargs, timeout=30.0) as http:
        sdk = TidalClient(http)
        if args.token:
            # Use the caller-provided token as-is (minimal scope deployments).
            pat = {"token": args.token, "scopes": ["provided"]}
            sdk.set_token(args.token)
        else:
            token = args.uid and await sdk.dev_token(args.uid, role=args.role)
            if not token and args.mock:
                token = await sdk.dev_token("demo")
            if not token:
                raise SdkError("provide --token or --uid (or use --mock)")
            sdk.set_token(token)
            created = await sdk.create_pat()
            sdk.set_token(created["token"])
            # The creation response is ``{token, pat: <metadata>}`` so the
            # plaintext is returned exactly once alongside token metadata.
            pat = {"token": created["token"], **created["pat"]}

        credential = await sdk.register_mcp_credential()
        connector = await sdk.configure_connector(
            credential_id=credential["id"], allowed_tools=["list_repos"]
        )
        submitted = await sdk.submit_task()
        if bundle is not None:
            await _finish_mock_task(bundle, submitted["id"])
        task = await sdk.wait_for_terminal(submitted["id"], timeout_s=args.timeout)
        distributions = await sdk.list_distributions(task["id"])
        return {
            "pat": _mask(pat["token"]),
            "pat_scopes": pat["scopes"],
            "connector_id": connector["connector_id"],
            "credential_id": credential["id"],
            "task_id": task["id"],
            "task_state": task["state"],
            "result_uri": task.get("result_uri"),
            "distributions": [
                {"id": item["id"], "state": item["state"]} for item in distributions
            ],
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default="", help="existing PAT")
    parser.add_argument("--uid", default="", help="dev uid for login")
    parser.add_argument("--role", default="employee")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument(
        "--mock",
        action="store_true",
        help="run the real API server in-process with memory stores",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = asyncio.run(run(args))
    except SdkError as exc:
        print(f"sdk_example failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())