"""Sandbox approval client: HTTP store and gate record metadata."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from tidal.workflow import StepDef

from tidal_runtime.errors import RetryableError
from tidal_runtime.step_handlers.approval_client import HttpApprovalStore
from tidal_runtime.step_handlers.approval_gate import (
    ApprovalGateHandler,
    ApprovalRecord,
)

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


def _record(**overrides) -> ApprovalRecord:
    values = {
        "approval_id": "ap-1",
        "action": "release",
        "args_hash": "abc",
        "approvers": ("rev1",),
        "approved_by": (),
        "required": 1,
        "state": "pending",
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=1),
        "token": "approval:v1:x",
        "task_id": "task-1",
        "tenant_id": "t1",
        "owner_uid": "emp1",
        "policy": "single",
        "note": "",
    }
    values.update(overrides)
    return ApprovalRecord(**values)


def _client_factory(transport: httpx.MockTransport):
    def factory(**kwargs):
        return httpx.AsyncClient(transport=transport, **kwargs)

    return factory


def test_http_store_binds_task_and_parses_upsert_response() -> None:
    async def _run() -> None:
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            body = json.loads(request.content)
            assert body["task_id"] == "task-1"
            assert body["tenant_id"] == "t1"
            body["approvers"] = ["rev-resolved"]
            return httpx.Response(
                200,
                json={"success": True, "data": body, "error": None, "meta": None},
            )

        store = HttpApprovalStore(
            "http://runner:8002",
            lambda: "task-token",
            client_factory=_client_factory(httpx.MockTransport(handler)),
        )
        store.bind_task("task-1", "t1", "emp1")
        updated = await store.upsert(
            _record(approvers=("role:security-officer",))
        )

        assert seen["method"] == "PUT"
        assert seen["url"] == (
            "http://runner:8002/internal/v1/tasks/task-1/approvals/ap-1"
        )
        assert seen["auth"] == "Bearer task-token"
        assert updated.approvers == ("rev-resolved",)
        assert updated.task_id == "task-1"

    asyncio.run(_run())


def test_http_store_returns_none_on_404_and_retries_on_5xx() -> None:
    async def _run() -> None:
        def not_found(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"success": False})

        store = HttpApprovalStore(
            "http://runner:8002",
            lambda: "task-token",
            client_factory=_client_factory(httpx.MockTransport(not_found)),
        )
        store.bind_task("task-1", "t1", "emp1")
        assert await store.get("missing") is None

        def unavailable(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"success": False})

        failing = HttpApprovalStore(
            "http://runner:8002",
            lambda: "task-token",
            client_factory=_client_factory(httpx.MockTransport(unavailable)),
        )
        failing.bind_task("task-1", "t1", "emp1")
        with pytest.raises(RetryableError):
            await failing.get("ap-1")

    asyncio.run(_run())


class RecordingStore:
    def __init__(self) -> None:
        self.bound: tuple[str, str, str] | None = None
        self.record: ApprovalRecord | None = None

    def bind_task(self, task_id: str, tenant_id: str, owner_uid: str) -> None:
        self.bound = (task_id, tenant_id, owner_uid)

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        return self.record

    async def upsert(self, record: ApprovalRecord) -> ApprovalRecord:
        self.record = record
        return record


class _Ctx:
    def __init__(self) -> None:
        self.task = SimpleNamespace(
            id="task-1", tenant_id="t1", owner_uid="emp1", params={}
        )
        self.params: dict[str, object] = {}
        self.resolved_context: dict[str, object] = {}


def test_gate_binds_task_identity_and_persists_metadata() -> None:
    async def _run() -> None:
        store = RecordingStore()
        handler = ApprovalGateHandler(store, clock=lambda: NOW, secret="s")
        step = StepDef(
            id="s1",
            type="approval_gate",
            outputs=["approval_record"],
            inputs={
                "policy": "single",
                "action": "release",
                "approvers": ["rev1"],
                "note": "L2 release",
            },
        )
        result = await handler.execute(step, _Ctx())
        assert result.status.value == "suspended"
        assert store.bound == ("task-1", "t1", "emp1")
        assert store.record is not None
        assert store.record.task_id == "task-1"
        assert store.record.tenant_id == "t1"
        assert store.record.owner_uid == "emp1"
        assert store.record.policy == "single"
        assert store.record.note == "L2 release"

    asyncio.run(_run())