"""Harbor scan-result admission gate (P2: image admission checks scan results).

Harbor's scan report is the evidence; the policy decides whether an image may
be admitted.  The gate is a pure function so the same thresholds apply to the
``harbor.check_admission`` MCP tool and to the inventory views.
"""

from __future__ import annotations

import httpx
import pytest

from services.mcpgateway.connectors.base import (
    StaticCredentialProvider,
    create_connector_app,
)
from services.mcpgateway.connectors.harbor import (
    ScanAdmissionPolicy,
    build_harbor_connector,
    evaluate_scan_admission,
)

HEADERS = {
    "content-type": "application/json",
    "accept": "application/json",
    "x-tidal-tenant": "tenant-1",
    "x-tidal-uid": "u-1",
    "x-tidal-task": "task-1",
}

SCAN_KEY = "application/vnd.security.vulnerability.report; version=1.1"


def _scan(
    *,
    status: str = "Success",
    critical: int = 0,
    high: int = 0,
    medium: int = 2,
) -> dict:
    return {
        "status": status,
        "severity": "High" if critical or high else "Low",
        "summary": {
            "total": critical + high + medium,
            "critical": critical,
            "high": high,
            "medium": medium,
            "low": 1,
            "fixable": critical + high,
        },
    }


def test_policy_allows_a_clean_scanned_image() -> None:
    decision = evaluate_scan_admission(_scan())
    assert decision["allowed"] is True
    assert decision["decision"] == "allow"
    assert decision["reasons"] == []
    assert decision["counts"]["critical"] == 0


def test_policy_denies_critical_and_high_findings() -> None:
    decision = evaluate_scan_admission(_scan(critical=1, high=2))
    assert decision["allowed"] is False
    assert decision["decision"] == "deny"
    assert decision["reasons"] == [
        "critical_vulnerabilities",
        "high_vulnerabilities",
    ]


def test_policy_denies_unscanned_and_running_images() -> None:
    assert evaluate_scan_admission({"status": "not_scanned", "summary": None})[
        "reasons"
    ] == ["scan_missing"]
    running = evaluate_scan_admission(_scan(status="Running"))
    assert running["allowed"] is False
    assert running["reasons"] == ["scan_incomplete"]
    assert evaluate_scan_admission(
        {"status": "Success", "summary": None}
    )["reasons"] == ["scan_summary_missing"]


def test_malformed_scan_summary_is_denied() -> None:
    decision = evaluate_scan_admission(
        {"status": "Success", "summary": {"critical": "many"}}
    )
    assert decision["allowed"] is False
    assert "scan_summary_invalid" in decision["reasons"]


def test_policy_thresholds_and_optional_scan() -> None:
    permissive = ScanAdmissionPolicy(
        max_critical=1, max_high=2, max_medium=None, require_scanned=False
    )
    assert evaluate_scan_admission(
        _scan(critical=1, high=2), permissive
    )["allowed"] is True
    assert evaluate_scan_admission(
        _scan(critical=2, high=0), permissive
    )["reasons"] == ["critical_vulnerabilities"]
    unlimited = ScanAdmissionPolicy(require_scanned=False)
    assert evaluate_scan_admission(
        {"status": "not_scanned", "summary": None}, unlimited
    )["allowed"] is True


def test_policy_accepts_plain_mapping_config() -> None:
    policy = ScanAdmissionPolicy.from_mapping(
        {"max_critical": 3, "max_high": 5, "require_scanned": False}
    )
    assert policy.max_critical == 3
    assert policy.max_high == 5
    assert policy.require_scanned is False
    assert "max_critical" in policy.as_dict()


class _Upstream:
    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for prefix, response in self.routes.items():
            if request.url.path.startswith(prefix):
                return response
        return httpx.Response(404, json={"message": "no route"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _provider() -> StaticCredentialProvider:
    return StaticCredentialProvider(
        {("harbor", "tenant-1"): {"Authorization": "Basic cm9ib3Q6c2VjcmV0"}}
    )


def _client(connector) -> httpx.AsyncClient:
    app = create_connector_app(connector)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://adapter.test"
    )


async def _call(client: httpx.AsyncClient, tool: str, arguments: dict):
    response = await client.post(
        "/mcp/harbor",
        headers={**HEADERS, "mcp-method": "tools/call", "mcp-name": tool},
        json={
            "jsonrpc": "2.0",
            "id": "r1",
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    return response.json()


def _ok(body: dict) -> dict:
    assert "error" not in body, body
    if isinstance(body.get("result"), dict) and "structuredContent" in body["result"]:
        return body["result"]["structuredContent"]
    content = body["result"]["content"][0]["text"]
    import json

    return json.loads(content)


def _artifact(critical: int, high: int) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "digest": "sha256:feed",
            "scan_overview": {
                SCAN_KEY: {
                    "scan_status": "Success",
                    "severity": "Critical" if critical else "High",
                    "summary": {
                        "total": critical + high,
                        "critical": critical,
                        "high": high,
                        "medium": 0,
                        "low": 0,
                        "fixable": critical + high,
                    },
                    "scanner": {"name": "Trivy"},
                }
            },
        },
    )


async def test_check_admission_tool_uses_scan_policy() -> None:
    upstream = _Upstream(
        {
            "/api/v2/projects/core/repositories/app/artifacts/vuln": _artifact(1, 2),
        }
    )
    connector = build_harbor_connector(
        base_url="https://harbor.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    args = {"project": "core", "repository": "app", "reference": "vuln"}
    async with _client(connector) as client:
        denied = _ok(await _call(client, "harbor.check_admission", args))
        report = _ok(await _call(client, "harbor.get_scan_report", args))
    assert denied["admission"]["allowed"] is False
    assert denied["admission"]["reasons"] == [
        "critical_vulnerabilities",
        "high_vulnerabilities",
    ]
    assert denied["scan"]["status"] == "Success"
    assert report["admission"]["allowed"] is False

    permissive = build_harbor_connector(
        base_url="https://harbor.example.com",
        credentials=_provider(),
        transport=upstream.transport,
        scan_policy={"max_critical": 1, "max_high": 2},
    )
    async with _client(permissive) as client:
        allowed = _ok(await _call(client, "harbor.check_admission", args))
    assert allowed["admission"]["allowed"] is True


async def test_unscanned_inventory_is_denied_by_default_policy() -> None:
    upstream = _Upstream(
        {
            "/api/v2/projects/core/repositories/app/artifacts": httpx.Response(
                200, json=[{"digest": "sha256:abc", "tags": [{"name": "v1"}]}]
            ),
        }
    )
    connector = build_harbor_connector(
        base_url="https://harbor.example.com",
        credentials=_provider(),
        transport=upstream.transport,
    )
    async with _client(connector) as client:
        body = _ok(
            await _call(
                client,
                "harbor.list_artifacts",
                {"project": "core", "repository": "app"},
            )
        )
    item = body["items"][0]
    assert item["scan"]["status"] == "not_scanned"
    assert item["admission"]["allowed"] is False
    assert item["admission"]["reasons"] == ["scan_missing"]


def test_scan_admission_policy_rejects_negative_thresholds() -> None:
    with pytest.raises(ValueError):
        ScanAdmissionPolicy(max_critical=-1)