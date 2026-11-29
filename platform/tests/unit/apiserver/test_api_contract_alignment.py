"""Shared contract test: backend responses must satisfy the MSW/TS contract.

The contract file is shared with ``console/tests/contract/apiContract.test.ts``
so the three layers (Pydantic responses, TypeScript types via compile-time
checks, and MSW responses) cannot drift independently.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FixedClock,
    code_dev_payload,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
    seed_usage,
)
from tidal.statemachine import TaskState

CONTRACT_PATH = (
    Path(__file__).resolve().parents[4]
    / "console"
    / "tests"
    / "contract"
    / "api-contract.json"
)
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
SCHEMAS: dict[str, Any] = CONTRACT["schemas"]
ENDPOINTS: dict[str, dict[str, Any]] = CONTRACT["endpoints"]
VAULT_KEY = base64.b64encode(b"\x22" * 32).decode()

SETTINGS = make_settings(
    credential_allowed_hosts=["git.example.com"],
    credential_require_allowlist=True,
    vault_master_key_ref=VAULT_KEY,
)
PERIOD = "2026-11"


def _fail(path: str, message: str) -> None:
    raise AssertionError(f"{path}: {message}")


def _validate(value: Any, spec: Any, path: str) -> None:
    if isinstance(spec, str):
        if spec in SCHEMAS:
            _validate(value, SCHEMAS[spec], path)
            return
        nullable = "|" in spec
        kind = spec.split("|", 1)[0]
        if nullable and value is None:
            return
        if kind == "string" and not isinstance(value, str):
            _fail(path, f"expected string, got {type(value).__name__}")
        if kind == "integer" and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            _fail(path, f"expected integer, got {value!r}")
        if kind == "number" and (
            not isinstance(value, (int, float)) or isinstance(value, bool)
        ):
            _fail(path, f"expected number, got {value!r}")
        if kind == "boolean" and not isinstance(value, bool):
            _fail(path, f"expected boolean, got {value!r}")
        if kind == "object" and not isinstance(value, dict):
            _fail(path, "expected object")
        if kind == "array" and not isinstance(value, list):
            _fail(path, "expected array")
        if kind not in {
            "string",
            "integer",
            "number",
            "boolean",
            "object",
            "array",
        }:
            _fail(path, f"unknown contract type {spec}")
        return
    if isinstance(spec, list):
        _fail(path, "array literal specs are not supported")
    if not isinstance(spec, dict):
        _fail(path, "invalid contract spec")
    if "enum" in spec:
        if value not in spec["enum"]:
            _fail(path, f"expected one of {spec['enum']}, got {value!r}")
        return
    if spec.get("type") == "array":
        if not isinstance(value, list):
            _fail(path, "expected array")
        for index, item in enumerate(value):
            _validate(item, spec.get("items"), f"{path}[{index}]")
        return
    if not isinstance(value, dict):
        _fail(path, f"expected object, got {type(value).__name__}")
    for key, child in spec.items():
        _validate(value.get(key), child, f"{path}.{key}")


def _expect(
    endpoint: str,
    response,
    *,
    status: int = 200,
) -> Any:
    assert response.status_code == status, (endpoint, response.text)
    body = response.json()
    assert body["success"] is True, (endpoint, body)
    assert body["error"] is None, (endpoint, body)
    assert body["data"] is not None, (endpoint, body)
    _validate(body["data"], ENDPOINTS[endpoint]["data"], f"{endpoint}.data")
    if ENDPOINTS[endpoint].get("paginated"):
        meta = body["meta"]
        assert isinstance(meta, dict), (endpoint, body)
        for key in ("total", "page", "limit"):
            assert isinstance(meta[key], int), (endpoint, meta)
        total = meta["total"]
        assert total >= len(body["data"]) if isinstance(body["data"], list) else True
    return body["data"]


@pytest.fixture
def contract_settings() -> Any:
    return SETTINGS


@pytest.fixture
def contract_app(clock: FixedClock, contract_settings):
    return create_app(contract_settings, memory_bundle(clock=clock.now))


@pytest.fixture
async def contract_client(contract_app):
    async with AsyncClient(
        transport=ASGITransport(app=contract_app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


@pytest.fixture
def contract_auth(clock: FixedClock, contract_settings):
    def _auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
        return headers_for(contract_settings, clock, uid, tenant_id, role)

    return _auth


async def _seed_world(bundle) -> None:
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t2", "u2")
    await seed_tenant(bundle, "tadmin", "root")
    await seed_usage(bundle, "t1", tokens=1200, cpu_seconds=3600)
    await seed_usage(bundle, "t2", tokens=800, cpu_seconds=1800)
    await seed_task(bundle, tenant_id="t1", owner_uid="u1", task_id="a" * 32)
    await seed_task(bundle, tenant_id="t2", owner_uid="u2", task_id="b" * 32)


async def test_auth_and_pat_contract(contract_client, contract_app, contract_auth):
    bundle = contract_app.state.repos
    await _seed_world(bundle)
    login = await contract_client.post(
        "/api/v1/auth/dev-login", json={"uid": "u1", "tenant_id": "t1"}
    )
    data = _expect("auth.dev_login", login)
    token = data["access_token"]

    refreshed = await contract_client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": data["refresh_token"]},
    )
    _expect("auth.refresh", refreshed)

    me = await contract_client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    _expect("auth.me", me)

    logout = await contract_client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": refreshed.json()["data"]["refresh_token"]},
        headers={"Authorization": f"Bearer {token}"},
    )
    _expect("auth.logout", logout)

    headers = contract_auth("u1", "t1")
    issue = await contract_client.post(
        "/api/v1/auth/pats",
        json={
            "name": "contract",
            "scopes": ["tasks:read", "pats:manage", "credentials:read"],
            "expires_in_days": 7,
        },
        headers=headers,
    )
    issue_data = _expect("auth.pat_create", issue, status=201)
    assert issue_data["token"].startswith("pat_u1_")

    listed = await contract_client.get("/api/v1/auth/pats", headers=headers)
    rows = _expect("auth.pat_list", listed)
    assert any(row["id"] == issue_data["pat"]["id"] for row in rows)


async def test_task_contract(contract_client, contract_app, contract_auth):
    bundle = contract_app.state.repos
    await _seed_world(bundle)
    headers = contract_auth("u1", "t1")

    created = await contract_client.post(
        "/api/v1/tasks",
        json={
            **code_dev_payload(title="contract alignment task"),
            "deadline": "2026-11-21T00:00:00Z",
        },
        headers={**headers, "Idempotency-Key": "contract-key-0001"},
    )
    task = _expect("tasks.create", created, status=201)
    assert task["idempotency_key"] == "contract-key-0001"

    conflict = await contract_client.post(
        "/api/v1/tasks",
        json={
            **code_dev_payload(title="different body"),
            "deadline": "2026-11-21T00:00:00Z",
        },
        headers={**headers, "Idempotency-Key": "contract-key-0001"},
    )
    assert conflict.status_code == 409
    conflict_body = conflict.json()
    assert conflict_body["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert conflict_body["error"]["details"] == [{"task_id": task["id"]}]

    listed = await contract_client.get(
        "/api/v1/tasks?page=1&limit=5&q=contract", headers=headers
    )
    _expect("tasks.list", listed)

    detail = await contract_client.get(f"/api/v1/tasks/{task['id']}", headers=headers)
    _expect("tasks.get", detail)

    events = await contract_client.get(
        f"/api/v1/tasks/{task['id']}/events", headers=headers
    )
    _expect("tasks.events", events)

    logs = await contract_client.get(
        f"/api/v1/tasks/{task['id']}/logs?tail=50", headers=headers
    )
    _expect("tasks.logs", logs)

    artifacts = await contract_client.get(
        f"/api/v1/tasks/{task['id']}/artifacts", headers=headers
    )
    _expect("tasks.artifacts", artifacts)

    succeeded = await seed_task(
        bundle, tenant_id="t1", owner_uid="u1", state=TaskState.SUCCEEDED
    )
    succeeded = succeeded.model_copy(
        update={
            "result_uri": f"s3://tidal-artifacts/t1/{succeeded.id}/structured.md"
        }
    )
    await bundle.tasks.save(succeeded)
    sign = await contract_client.get(
        f"/api/v1/tasks/{succeeded.id}/artifacts/sign?path=structured.md",
        headers=headers,
    )
    _expect("tasks.sign", sign)

    cancelled = await contract_client.post(
        f"/api/v1/tasks/{task['id']}/cancel",
        json={"reason": "contract"},
        headers=headers,
    )
    _expect("tasks.cancel", cancelled)

    position = await contract_client.get(
        f"/api/v1/queue/position/{succeeded.id}", headers=headers
    )
    _expect("queue.position", position)

    upload = await contract_client.post(
        "/api/v1/uploads",
        files={"file": ("contract.txt", b"contract", "text/plain")},
        headers=headers,
    )
    upload_data = _expect("uploads.create", upload, status=201)
    assert upload_data["uri"].startswith("s3://tidal-artifacts/t1/uploads/")


async def test_templates_status_usage_tenant_audit_contract(
    contract_client, contract_app, contract_auth
):
    bundle = contract_app.state.repos
    await _seed_world(bundle)
    headers = contract_auth("u1", "t1")

    _expect(
        "templates.list",
        await contract_client.get("/api/v1/templates", headers=headers),
    )
    status = _expect(
        "tidal.status",
        await contract_client.get("/api/v1/tidal/status", headers=headers),
    )
    assert status["window"]["state"] in {"OPEN", "CLOSED", "DRAINING"}
    _expect(
        "tidal.headroom",
        await contract_client.get("/api/v1/tidal/headroom", headers=headers),
    )
    _expect(
        "tidal.metrics",
        await contract_client.get("/api/v1/tidal/metrics?window=1h", headers=headers),
    )
    _expect(
        "usage.daily",
        await contract_client.get("/api/v1/usage/daily?page=1&limit=10", headers=headers),
    )
    _expect(
        "usage.top",
        await contract_client.get("/api/v1/usage/top?limit=5", headers=headers),
    )

    admin = contract_auth("root", "tadmin", role="platform-admin")
    tenants = _expect(
        "tenants.list", await contract_client.get("/api/v1/tenants", headers=admin)
    )
    target = tenants[0]
    quota = dict(target["quota"])
    quota["max_concurrent"] = quota["max_concurrent"] + 1
    _expect(
        "tenants.patch_quota",
        await contract_client.patch(
            f"/api/v1/tenants/{target['id']}/quota", json=quota, headers=admin
        ),
    )
    _expect(
        "audit.list",
        await contract_client.get("/api/v1/audit?page=1&limit=5", headers=admin),
    )


async def test_settlement_credentials_notifications_mcp_scheduling_contract(
    contract_client, contract_app, contract_auth
):
    bundle = contract_app.state.repos
    await _seed_world(bundle)

    admin = contract_auth("root", "tadmin", role="platform-admin")
    tenant_admin = contract_auth("root", "t1", role="tenant-admin")
    _expect(
        "settlements.list",
        await contract_client.get("/api/v1/settlements", headers=tenant_admin),
    )
    generated = _expect(
        "settlements.generate",
        await contract_client.post(
            "/api/v1/settlements/generate",
            json={"period": PERIOD, "tenant_id": "t1"},
            headers=admin,
        ),
        status=201,
    )
    _expect(
        "settlements.events",
        await contract_client.get(
            f"/api/v1/settlements/{generated['id']}/events", headers=admin
        ),
    )

    employee = contract_auth("u1", "t1")
    _expect(
        "credentials.list",
        await contract_client.get("/api/v1/credentials", headers=employee),
    )
    credential = _expect(
        "credentials.create",
        await contract_client.post(
            "/api/v1/credentials",
            json={
                "purpose": "git_clone",
                "host": "git.example.com",
                "scope": {"repo": "team/svc"},
                "secret": "plaintext-secret",
                "ttl_s": 3600,
            },
            headers=employee,
        ),
        status=201,
    )
    _expect(
        "credentials.delete",
        await contract_client.delete(
            f"/api/v1/credentials/{credential['id']}", headers=employee
        ),
    )

    _expect(
        "notifications.get",
        await contract_client.get(
            "/api/v1/notifications/preferences", headers=employee
        ),
    )
    _expect(
        "notifications.put",
        await contract_client.put(
            "/api/v1/notifications/preferences",
            json={
                "channels": ["inapp"],
                "events": ["task.succeeded"],
                "im_webhook": None,
                "email": None,
            },
            headers=employee,
        ),
    )

    catalog = _expect(
        "mcp.catalog",
        await contract_client.get("/api/v1/mcp/catalog", headers=employee),
    )
    assert len(catalog) == 41
    config = _expect(
        "mcp.config_create",
        await contract_client.post(
            "/api/v1/mcp/my-connectors",
            json={
                "connector_id": "A01",
                "credential_id": None,
                "allowed_tools": ["list_repos"],
                "defaults": {},
            },
            headers=employee,
        ),
        status=201,
    )
    _expect(
        "mcp.config_list",
        await contract_client.get("/api/v1/mcp/my-connectors", headers=employee),
    )
    _expect(
        "mcp.config_update",
        await contract_client.put(
            f"/api/v1/mcp/my-connectors/{config['id']}",
            json={
                "credential_id": None,
                "allowed_tools": ["list_repos", "get_file"],
                "defaults": {},
            },
            headers=employee,
        ),
    )
    _expect(
        "mcp.config_delete",
        await contract_client.delete(
            f"/api/v1/mcp/my-connectors/{config['id']}", headers=employee
        ),
    )

    policy = _expect(
        "scheduling.policy_get",
        await contract_client.get("/api/v1/admin/scheduling-policy", headers=admin),
    )
    _expect(
        "scheduling.policy_put",
        await contract_client.put(
            "/api/v1/admin/scheduling-policy", json=policy, headers=admin
        ),
    )
    _expect(
        "scheduling.live",
        await contract_client.get("/api/v1/scheduling/live", headers=admin),
    )
    _expect(
        "scheduling.pause",
        await contract_client.post(
            "/api/v1/admin/scheduling/pause", json={"global": True}, headers=admin
        ),
    )
    _expect(
        "scheduling.resume",
        await contract_client.post(
            "/api/v1/admin/scheduling/resume", json={"global": True}, headers=admin
        ),
    )


async def test_review_feedback_metrics_contract(
    contract_client, contract_app, contract_auth
):
    bundle = contract_app.state.repos
    await _seed_world(bundle)

    async def succeeded(task_id: str):
        task = await seed_task(
            bundle,
            tenant_id="t1",
            owner_uid="u1",
            task_id=task_id,
            state=TaskState.SUCCEEDED,
        )
        task = task.model_copy(
            update={"result_uri": f"s3://tidal-artifacts/t1/{task_id}/out.md"}
        )
        await bundle.tasks.save(task)
        return task

    adopt_task = await succeeded("c" * 32)
    reject_task = await succeeded("d" * 32)
    edit_task = await succeeded("e" * 32)
    headers = contract_auth("u1", "t1")

    queue = _expect(
        "review.queue",
        await contract_client.get(
            "/api/v1/review/queue?state=pending&page=1&limit=10", headers=headers
        ),
    )
    assert {adopt_task.id, reject_task.id, edit_task.id} <= {
        row["task_id"] for row in queue
    }
    _expect(
        "review.detail",
        await contract_client.get(f"/api/v1/review/{adopt_task.id}", headers=headers),
    )
    _expect(
        "review.adopt",
        await contract_client.post(
            f"/api/v1/review/{adopt_task.id}/adopt", headers=headers
        ),
    )
    _expect(
        "review.reject",
        await contract_client.post(
            f"/api/v1/review/{reject_task.id}/reject",
            json={"feedback": "补充边界用例", "rerun": False},
            headers=headers,
        ),
    )
    _expect(
        "review.adopt_edits",
        await contract_client.post(
            f"/api/v1/review/{edit_task.id}/adopt-with-edits",
            json={"edited_artifact": "# human edited"},
            headers=headers,
        ),
    )

    _expect(
        "feedback.create",
        await contract_client.post(
            f"/api/v1/tasks/{adopt_task.id}/feedback",
            json={
                "time_saved_hours": 2.5,
                "quality_rating": 5,
                "usefulness": 4,
                "suggestions": "contract",
            },
            headers=headers,
        ),
        status=201,
    )
    _expect(
        "feedback.get",
        await contract_client.get(
            f"/api/v1/tasks/{adopt_task.id}/feedback", headers=headers
        ),
    )

    _expect(
        "metrics.adoption",
        await contract_client.get(
            f"/api/v1/metrics/adoption?period={PERIOD}", headers=headers
        ),
    )
    _expect(
        "metrics.value",
        await contract_client.get(
            f"/api/v1/metrics/value?period={PERIOD}", headers=headers
        ),
    )
    tenant_admin = contract_auth("root", "t1", role="tenant-admin")
    _expect(
        "metrics.showback",
        await contract_client.get(
            f"/api/v1/metrics/showback?period={PERIOD}", headers=tenant_admin
        ),
    )


async def test_subscription_contract(
    contract_client, contract_app, contract_auth
) -> None:
    await _seed_world(contract_app.state.repos)
    headers = contract_auth("u1", "t1")

    presets = _expect(
        "subscriptions.presets",
        await contract_client.get("/api/v1/subscriptions/presets", headers=headers),
    )
    assert len(presets) == 14

    created = _expect(
        "subscriptions.create",
        await contract_client.post(
            "/api/v1/subscriptions",
            json={
                "workflow_id": "US-431",
                "cron": "0 6 * * 1",
                "task_type": "data",
                "params": {"versions": ["sample"]},
            },
            headers=headers,
        ),
        status=201,
    )
    subscription_id = created["id"]

    listed = _expect(
        "subscriptions.list",
        await contract_client.get("/api/v1/subscriptions", headers=headers),
    )
    assert any(row["id"] == subscription_id for row in listed)

    _expect(
        "subscriptions.get",
        await contract_client.get(
            f"/api/v1/subscriptions/{subscription_id}", headers=headers
        ),
    )
    _expect(
        "subscriptions.update",
        await contract_client.patch(
            f"/api/v1/subscriptions/{subscription_id}",
            json={"enabled": False},
            headers=headers,
        ),
    )
    _expect(
        "subscriptions.trigger",
        await contract_client.post(
            f"/api/v1/subscriptions/{subscription_id}/trigger", headers=headers
        ),
        status=202,
    )
    _expect(
        "subscriptions.delete",
        await contract_client.delete(
            f"/api/v1/subscriptions/{subscription_id}", headers=headers
        ),
    )


# Review workbench endpoints (Spec 15) are part of the committed console
# snapshot; the OpenAPI drift test below compares the full published spec.
REVIEW_WORKBENCH_PATHS = frozenset(
    {
        "/api/v1/review/queue",
        "/api/v1/review/{task_id}",
        "/api/v1/review/{task_id}/adopt",
        "/api/v1/review/{task_id}/reject",
        "/api/v1/review/{task_id}/adopt-with-edits",
        "/api/v1/tasks/{task_id}/feedback",
        "/api/v1/metrics/adoption",
        "/api/v1/metrics/value",
        "/api/v1/metrics/showback",
    }
)


SUBSCRIPTION_PATHS = frozenset(
    {
        "/api/v1/subscriptions",
        "/api/v1/subscriptions/presets",
        "/api/v1/subscriptions/{subscription_id}",
        "/api/v1/subscriptions/{subscription_id}/trigger",
    }
)


def test_openapi_snapshot_matches_console_mock(contract_app):
    """FastAPI's published spec must equal the committed MSW snapshot.

    The review/feedback/metrics (Spec 15) and SCIM group endpoints are part of
    the committed console mock, so the whole document is compared exactly: any
    additive backend route or schema change must ship with a refreshed
    snapshot instead of silently drifting past the console.
    """

    snapshot_path = CONTRACT_PATH.parents[2] / "src" / "mocks" / "openapi.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    generated = json.loads(
        json.dumps(contract_app.openapi(), ensure_ascii=False, sort_keys=True)
    )
    assert set(generated["paths"]) >= REVIEW_WORKBENCH_PATHS
    assert set(generated["paths"]) >= SUBSCRIPTION_PATHS
    assert set(snapshot["paths"]) >= REVIEW_WORKBENCH_PATHS
    assert set(snapshot["paths"]) >= SUBSCRIPTION_PATHS
    for path in REVIEW_WORKBENCH_PATHS:
        assert snapshot["paths"][path] == generated["paths"][path]
    assert generated == snapshot
    assert "/api/v1/mcp/my-connectors" in generated["paths"]
    assert "/api/v1/auth/pats" in generated["paths"]
    assert generated["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"

async def test_workflow_catalogue_contract(contract_client, contract_auth):
    """GET /workflows and /workflows/{id} carry the submit contract."""

    headers = contract_auth("u1", "t1")
    listing = _expect(
        "workflows.list",
        await contract_client.get(
            "/api/v1/workflows?page=1&limit=5", headers=headers
        ),
    )
    assert listing, "the repository workflow bundle must be discoverable"
    entry = listing[0]
    assert entry["params_schema"]["type"] == "object"
    assert isinstance(entry["distribution_kinds"], list)
    detail = _expect(
        "workflows.get",
        await contract_client.get(f"/api/v1/workflows/{entry['id']}", headers=headers),
    )
    assert detail["id"] == entry["id"]
    assert detail["params_schema"] == entry["params_schema"]


async def test_approval_gate_contract(
    contract_client, contract_app, contract_auth
):
    """List/sign/reject a workflow approval gate over the public API."""

    from datetime import UTC, datetime, timedelta

    from tidal.task_approval import TaskApproval

    bundle = contract_app.state.repos
    await _seed_world(bundle)
    task = await seed_task(
        bundle,
        tenant_id="t1",
        owner_uid="u1",
        task_id="f" * 32,
        state=TaskState.SUCCEEDED,
    )
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    store = contract_app.state.task_approval_service._store
    for approval_id, approvers in (
        ("ap-contract-approve", ("u1", "u2")),
        ("ap-contract-reject", ("u1", "u2")),
    ):
        await store.upsert(
            TaskApproval(
                approval_id=approval_id,
                task_id=task.id,
                tenant_id="t1",
                owner_uid="u1",
                action="git_push",
                args_hash="a" * 64,
                approvers=approvers,
                required=1,
                created_at=now,
                expires_at=now + timedelta(days=1),
            )
        )

    headers = contract_auth("u1", "t1")
    rows = _expect(
        "approvals.list",
        await contract_client.get(
            f"/api/v1/tasks/{task.id}/approvals", headers=headers
        ),
    )
    assert {row["approval_id"] for row in rows} == {
        "ap-contract-approve",
        "ap-contract-reject",
    }
    approved = _expect(
        "approvals.approve",
        await contract_client.post(
            f"/api/v1/tasks/{task.id}/approvals/ap-contract-approve/approve",
            headers=headers,
        ),
    )
    assert approved["state"] == "approved"
    assert approved["signed_by_me"] is True
    rejected = _expect(
        "approvals.reject",
        await contract_client.post(
            f"/api/v1/tasks/{task.id}/approvals/ap-contract-reject/reject",
            headers=headers,
        ),
    )
    assert rejected["state"] == "rejected"


async def test_distribution_contract(contract_client, contract_app, contract_auth):
    """Task distribution listing matches the console record shape."""

    from datetime import UTC, datetime

    from tidal.distribution import DistributionRecord, DistributionTarget

    bundle = contract_app.state.repos
    await _seed_world(bundle)
    task = await seed_task(
        bundle,
        tenant_id="t1",
        owner_uid="u1",
        task_id="9" * 32,
        state=TaskState.SUCCEEDED,
    )
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    record = DistributionRecord(
        id="dist-contract",
        task_id=task.id,
        owner_uid="u1",
        target=DistributionTarget(
            kind="git_push",
            host="git.example.com",
            repo="org/demo",
            branch="main",
            create_mr=True,
        ),
        state="delivered",
        attempts=1,
        result_ref="https://git.example.com/org/demo/-/merge_requests/1",
        created_at=now,
        updated_at=now,
    )
    assert bundle.distributions is not None
    await bundle.distributions.save(record)

    rows = _expect(
        "distributions.list",
        await contract_client.get(
            f"/api/v1/tasks/{task.id}/distributions",
            headers=contract_auth("u1", "t1"),
        ),
    )
    assert len(rows) == 1
    assert rows[0]["target"]["kind"] == "git_push"
    assert rows[0]["state"] == "delivered"
    assert rows[0]["result_ref"].endswith("/1")
