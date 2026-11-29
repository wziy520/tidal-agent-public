"""Iteration 9: sandbox step/command audit relay on the runner."""

from __future__ import annotations

import json

from httpx import ASGITransport, AsyncClient

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator


class _AuditRepo:
    def __init__(self) -> None:
        self.entries: list[object] = []

    async def append(self, entry) -> str:
        self.entries.append(entry)
        return "hash"


def _app(repo: _AuditRepo):
    secret = "task-secret-0123456789abcdef"
    validator = TokenValidator(secret)
    app = create_app(
        RunnerServices(token_validator=validator, audit=repo)
    )
    return app, validator


def _client(app, token: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runner",
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_sandbox_audit_is_tenant_bound_and_hash_ready() -> None:
    repo = _AuditRepo()
    app, validator = _app(repo)
    token = validator.issue("task-1", "t1")
    async with _client(app, token) as client:
        response = await client.post(
            "/internal/v1/tasks/task-1/audit",
            json={
                "action": "sandbox.code_run.completed",
                "target": "task-1",
                "payload": {"command": "pytest", "exit": 0, "duration_ms": 12},
                "ts": "2026-11-24T10:00:00+00:00",
            },
        )
    assert response.status_code == 202, response.text
    assert response.json()["data"] == {"task_id": "task-1", "written": 1}
    entry = repo.entries[0]
    assert entry.tenant_id == "t1"
    assert entry.actor == "task:task-1"
    assert entry.action == "sandbox.code_run.completed"
    assert entry.payload["exit"] == 0
    assert entry.ts.isoformat() == "2026-11-24T10:00:00+00:00"


async def test_sandbox_audit_accepts_batches() -> None:
    repo = _AuditRepo()
    app, validator = _app(repo)
    token = validator.issue("task-1", "t1")
    async with _client(app, token) as client:
        response = await client.post(
            "/internal/v1/tasks/task-1/audit",
            json={
                "events": [
                    {"action": "workflow.step.completed", "payload": {"step": "s1"}},
                    {"action": "sandbox.code_run.started", "payload": {"argv_count": 2}},
                ]
            },
        )
    assert response.status_code == 202, response.text
    assert len(repo.entries) == 2


async def test_sandbox_audit_rejects_a_foreign_task_token() -> None:
    repo = _AuditRepo()
    app, validator = _app(repo)
    token = validator.issue("task-2", "t1")
    async with _client(app, token) as client:
        response = await client.post(
            "/internal/v1/tasks/task-1/audit",
            json={"action": "sandbox.code_run.started"},
        )
    assert response.status_code == 403, response.text
    assert repo.entries == []


async def test_sandbox_audit_bounds_the_payload() -> None:
    repo = _AuditRepo()
    app, validator = _app(repo)
    token = validator.issue("task-1", "t1")
    huge = {"blob": "x" * (17 * 1024)}
    async with _client(app, token) as client:
        response = await client.post(
            "/internal/v1/tasks/task-1/audit",
            json={"action": "sandbox.code_run.completed", "payload": huge},
        )
    assert response.status_code == 400, response.text
    assert repo.entries == []
    assert json.loads(response.text)["error"]["code"] == "validation_error"