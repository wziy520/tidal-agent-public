"""PEP-1 and RBAC must also gate MCP tool submissions.

Before this regression suite the REST route enforced PEP-1, but the platform
MCP server called the task service directly: a policy-denied user could queue
work from an IDE, and an auditor could regain write tools by minting a PAT.
"""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.policy.bundle import PolicyData
from tests.unit.apiserver.conftest import (
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.authz import Decision

MCP_PATH = "/mcp/tidal"


class DenyClient:
    mode = "enforce"
    data = PolicyData()

    def __init__(self, reason: str = "export_control_denied") -> None:
        self.reason = reason
        self.calls = 0

    async def decide(self, request, *, pep=None):  # noqa: ARG002 - protocol shape
        self.calls += 1
        return Decision(
            allowed=False,
            policy_id="hard.export_control",
            reason=self.reason,
            hard_deny=True,
        )


def submit_arguments() -> dict:
    return {
        "task_type": "code_dev",
        "title": "mcp submission",
        "params": {
            "repo_url": "https://github.com/example/repo",
            "instruction": "do the thing",
        },
    }


def tools_call(arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "tidal_submit_task", "arguments": arguments},
    }


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_mcp_submission_is_denied_by_pep1_and_creates_no_task(clock):
    settings = make_settings(policy_mode="enforce")
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "u1")
    deny = DenyClient()
    app = create_app(settings, bundle, policy_client=deny)
    headers = headers_for(settings, clock, "u1", "t1")
    async with _client(app) as client:
        response = await client.post(MCP_PATH, json=tools_call(submit_arguments()), headers=headers)

    assert response.status_code == 200
    body = response.json()["result"]
    assert body["isError"] is True
    assert body["structuredContent"]["code"] == "EXPORT_CONTROL_DENIED"
    assert deny.calls == 1
    _, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 0
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "policy.denied" in [entry.action for entry in entries]


async def test_auditor_pat_cannot_use_write_tools(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "aud")
    app = create_app(settings, bundle)
    auditor = headers_for(settings, clock, "aud", "t1", role="auditor")
    async with _client(app) as client:
        issued = await client.post(
            "/api/v1/auth/pats",
            json={"name": "auditor-write", "scopes": ["tasks:write"]},
            headers=auditor,
        )
        assert issued.status_code == 201, issued.text
        pat = issued.json()["data"]["token"]
        response = await client.post(
            MCP_PATH,
            json=tools_call(submit_arguments()),
            headers={"Authorization": f"Bearer {pat}"},
        )

    assert response.status_code == 200
    body = response.json()["result"]
    assert body["isError"] is True
    assert body["structuredContent"]["code"] == "FORBIDDEN"
    _, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 0


async def test_employee_mcp_submission_still_works_under_shadow_policy(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "u1")
    app = create_app(settings, bundle)
    headers = headers_for(settings, clock, "u1", "t1")
    async with _client(app) as client:
        response = await client.post(MCP_PATH, json=tools_call(submit_arguments()), headers=headers)
    body = response.json()["result"]
    assert body.get("isError") is not True
    assert body["structuredContent"]["state"] == "QUEUED"