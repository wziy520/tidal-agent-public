"""Iteration-7 P0 runner regressions: artifact cache producer + approval relay."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from httpx import ASGITransport, AsyncClient

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator
from services.runner.review_artifacts import TaskArtifactCacheProducer
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState
from tidal.task_approval import MemoryTaskApprovalStore

NOW = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)


class FakeReader:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    async def get_bytes(self, uri: str) -> bytes:
        return self._objects[uri]


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.values[key] = value
        self.ttls[key] = ttl


def _task(**overrides) -> Task:
    values = {
        "id": "task-artifacts",
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "task_type": TaskType.CODE_DEV,
        "title": "code change",
        "params": {"original_params": {"instruction": "fix the flaky test"}},
        "state": TaskState.SUCCEEDED,
        "created_at": NOW,
        "updated_at": NOW,
        "result_uri": "s3://bucket/tenants/t1/task/artifacts/manifest.json",
        "clearance": "L2",
    }
    values.update(overrides)
    return Task(**values)


async def test_cache_producer_persists_manifest_diff_preview_and_self_review():
    manifest_uri = "s3://bucket/tenants/t1/task/artifacts/manifest.json"
    reader = FakeReader(
        {
            manifest_uri: json.dumps(
                {
                    "task_id": "task-artifacts",
                    "files": [
                        {
                            "name": "fix.patch",
                            "uri": "s3://bucket/fix.patch",
                            "size": 20,
                            "sha256": "a",
                        },
                        {
                            "name": "summary.md",
                            "uri": "s3://bucket/summary.md",
                            "size": 18,
                            "sha256": "b",
                        },
                        {
                            "name": "output.md",
                            "uri": "s3://bucket/output.md",
                            "size": 12,
                            "sha256": "c",
                        },
                    ],
                }
            ).encode(),
            "s3://bucket/fix.patch": b"--- a/x\n+++ b/x\n+fix\n",
            "s3://bucket/summary.md": b"self review: looks good",
            "s3://bucket/output.md": b"# document",
        }
    )
    redis = FakeRedis()
    producer = TaskArtifactCacheProducer(redis, reader, clock=lambda: NOW)
    await producer(_task())

    payload = json.loads(redis.values["task:artifacts:task-artifacts"])
    assert payload["diff_summary"].startswith("--- a/x")
    assert payload["ai_self_review"].startswith("self review")
    assert payload["document_preview"] == "# document"
    assert payload["result_uri"].endswith("manifest.json")
    assert len(payload["artifacts"]) == 3
    assert payload["artifacts"][0]["diff"].startswith("--- a/x")
    assert payload["manifest"]["task_id"] == "task-artifacts"


async def test_cache_producer_ignores_failed_tasks():
    redis = FakeRedis()
    producer = TaskArtifactCacheProducer(redis, FakeReader({}))
    await producer(_task(state=TaskState.FAILED))
    assert redis.values == {}


def _runner_app(store: MemoryTaskApprovalStore, resolver=None):
    secret = "task-secret-0123456789abcdef"

    async def _resolve(raw, owner_uid, required):
        assert raw == ["role:security-officer"]
        assert owner_uid == "emp1"
        return ("rev-resolved",)

    return (
        create_app(
            RunnerServices(
                token_validator=TokenValidator(secret),
                approvals=store,
                approval_resolver=resolver or _resolve,
            )
        ),
        TokenValidator(secret),
    )


async def test_runner_relays_approval_upsert_and_get_with_role_resolution():
    store = MemoryTaskApprovalStore()
    app, validator = _runner_app(store)
    token = validator.issue("task-1", "t1")
    headers = {"Authorization": f"Bearer {token}"}
    now = datetime.now(UTC)
    body = {
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "action": "release",
        "args_hash": "abc",
        "approvers": ["role:security-officer"],
        "required": 1,
        "policy": "single",
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
    }
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runner",
        headers=headers,
    ) as client:
        created = await client.put(
            "/internal/v1/tasks/task-1/approvals/ap-1", json=body
        )
        assert created.status_code == 200, created.text
        assert created.json()["data"]["approvers"] == ["rev-resolved"]

        fetched = await client.get(
            "/internal/v1/tasks/task-1/approvals/ap-1"
        )
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["data"]["tenant_id"] == "t1"

        mismatched = await client.get(
            "/internal/v1/tasks/task-2/approvals/ap-1"
        )
        assert mismatched.status_code == 403, mismatched.text


async def test_runner_preserves_signatures_when_gate_is_redispatched():
    store = MemoryTaskApprovalStore()
    app, validator = _runner_app(store)
    token = validator.issue("task-1", "t1")
    headers = {"Authorization": f"Bearer {token}"}
    now = datetime.now(UTC)
    base = {
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "action": "release",
        "args_hash": "abc",
        "approvers": ["rev-a", "rev-b"],
        "required": 2,
        "policy": "four_eyes",
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
    }
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runner",
        headers=headers,
    ) as client:
        first = await client.put(
            "/internal/v1/tasks/task-1/approvals/ap-1", json=base
        )
        assert first.status_code == 200, first.text
        record = await store.get("ap-1")
        assert record is not None
        await store.upsert(record.with_approval("rev-a", now))

        again = await client.put(
            "/internal/v1/tasks/task-1/approvals/ap-1", json=base
        )
        assert again.status_code == 200, again.text
        data = again.json()["data"]
        assert data["approved_by"] == ["rev-a"]
        assert data["state"] == "pending"