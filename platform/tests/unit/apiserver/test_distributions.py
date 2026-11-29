"""Distribution submission validation, listing and owner-scoped retry."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    FixedClock,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)
from tidal.distribution import CredentialPurpose, DistributionRecord, DistributionTarget

KEY = base64.b64encode(b"\x22" * 32).decode()
SETTINGS = make_settings(
    credential_allowed_hosts=["git.example.com", "hooks.example.com"],
    credential_require_allowlist=True,
    vault_master_key_ref=KEY,
    vault_platform_admins=["root"],
)
GIT_SCOPE = {"repo": "org/repo", "branch": "feature/*"}


def auth(uid: str, tenant_id: str, role: str = "employee") -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


def code_dev_payload(distribution=None, context_refs=None) -> dict:
    params = {
        "repo_url": "https://github.com/example/repo",
        "instruction": "do the thing",
    }
    if distribution is not None:
        params["distribution"] = distribution
    if context_refs is not None:
        params["context_refs"] = context_refs
    return {
        "task_type": "code_dev",
        "title": "distributed task",
        "params": params,
    }


class FakeDistributor:
    def __init__(self, updated: DistributionRecord | None = None) -> None:
        self.updated = updated
        self.calls: list[str] = []

    async def execute(self, record_id: str) -> DistributionRecord:
        self.calls.append(record_id)
        assert self.updated is not None
        return self.updated

    async def plan(self, task):
        return []


@asynccontextmanager
async def make_client(clock, *, distributor=None, settings=SETTINGS):
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle, distributor=distributor)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield app, bundle, client


async def register_credential(
    app, owner: str, purpose: CredentialPurpose, host: str, scope: dict
) -> None:
    await app.state.vault.register(owner, purpose, host, scope, b"secret", 3600)


async def test_submit_accepts_registered_git_credential(clock):
    async with make_client(clock) as (app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await register_credential(
            app, "emp1", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE
        )
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(
                distribution=[
                    {
                        "kind": "git_push",
                        "host": "git.example.com",
                        "repo": "org/repo",
                        "branch": "feature/x",
                    }
                ],
                context_refs=["mcp://kb/1"],
            ),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 201
        task_id = response.json()["data"]["id"]
        task = await bundle.tasks.get(task_id)
        assert task.params["distribution"][0]["host"] == "git.example.com"
        assert task.params["context_refs"] == ["mcp://kb/1"]


async def test_submit_rejects_host_without_owner_credential(clock):
    async with make_client(clock) as (app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(
                distribution=[
                    {
                        "kind": "git_push",
                        "host": "git.example.com",
                        "repo": "org/repo",
                        "branch": "feature/x",
                    }
                ]
            ),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_submit_rejects_another_users_credential(clock):
    async with make_client(clock) as (app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await seed_tenant(bundle, "t2", "emp2")
        await register_credential(
            app, "emp2", CredentialPurpose.GIT_PUSH, "git.example.com", GIT_SCOPE
        )
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(
                distribution=[
                    {
                        "kind": "git_push",
                        "host": "git.example.com",
                        "repo": "org/repo",
                        "branch": "feature/x",
                    }
                ]
            ),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400


async def test_webhook_target_requires_registered_host_and_public_address(clock):
    async with make_client(clock) as (app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await register_credential(
            app, "emp1", CredentialPurpose.WEBHOOK, "hooks.example.com", {}
        )
        ok_payload = code_dev_payload(
            distribution=[
                {"kind": "webhook", "webhook_url": "https://hooks.example.com/cb"}
            ]
        )
        allowed = await client.post(
            "/api/v1/tasks", json=ok_payload, headers=auth("emp1", "t1")
        )
        assert allowed.status_code == 201
        blocked = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(
                distribution=[
                    {"kind": "webhook", "webhook_url": "http://127.0.0.1/cb"}
                ]
            ),
            headers=auth("emp1", "t1"),
        )
        assert blocked.status_code == 400


async def test_file_sync_without_host_needs_no_credential(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(
                distribution=[{"kind": "file_sync", "path_prefix": "reports/2026"}]
            ),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 201


async def test_twelve_targets_rejected(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        targets = [{"kind": "console"} for _ in range(11)]
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(distribution=targets),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400


async def test_invalid_context_refs_rejected(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(context_refs=[1]),
            headers=auth("emp1", "t1"),
        )
        assert response.status_code == 400


async def seed_record(bundle, task, *, state: str, attempts: int = 1, owner=None):
    now: datetime = bundle.clock()
    record = DistributionRecord(
        id=f"d{state}{attempts}".ljust(32, "0"),
        task_id=task.id,
        owner_uid=owner or task.owner_uid,
        target=DistributionTarget(kind="console"),
        state=state,
        attempts=attempts,
        result_ref="abc123" if state == "delivered" else None,
        error="boom" if state == "failed" else None,
        created_at=now,
        updated_at=now,
    )
    await bundle.distributions.save(record)
    return record


async def test_list_distributions_is_owner_scoped(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await seed_tenant(bundle, "t2", "emp2")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        await seed_record(bundle, task, state="delivered")
        own = await client.get(
            f"/api/v1/tasks/{task.id}/distributions", headers=auth("emp1", "t1")
        )
        assert own.status_code == 200
        assert len(own.json()["data"]) == 1
        other = await client.get(
            f"/api/v1/tasks/{task.id}/distributions", headers=auth("emp2", "t2")
        )
        assert other.status_code == 404
        admin = await client.get(
            f"/api/v1/tasks/{task.id}/distributions",
            headers=auth("root", "platform", "platform-admin"),
        )
        assert admin.status_code == 200


async def test_retry_failed_record_without_executor(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(bundle, task, state="failed", attempts=1)
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry", headers=auth("emp1", "t1")
        )
        assert response.status_code == 200
        assert response.json()["data"]["state"] == "distributing"
        assert response.json()["data"]["attempts"] == 2
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "distribution.retry_requested" in [entry.action for entry in entries]


async def test_retry_with_executor_calls_distributor(clock):
    bundle_probe = memory_bundle(clock=clock.now)
    await seed_tenant(bundle_probe, "t1", "emp1")
    task = await seed_task(bundle_probe, tenant_id="t1", owner_uid="emp1")
    record = await seed_record(bundle_probe, task, state="failed", attempts=1)
    delivered = record.transition(
        "distributing", record.updated_at
    ).transition("delivered", record.updated_at, result_ref="sha-1")
    distributor = FakeDistributor(delivered)
    app = create_app(SETTINGS, bundle_probe, distributor=distributor)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry", headers=auth("emp1", "t1")
        )
    assert response.status_code == 200
    assert response.json()["data"]["state"] == "delivered"
    assert distributor.calls == [record.id]


@pytest.mark.parametrize("state,attempts", [("delivered", 1), ("failed", 3)])
async def test_retry_rejects_terminal_or_exhausted(clock, state, attempts):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(bundle, task, state=state, attempts=attempts)
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry", headers=auth("emp1", "t1")
        )
        assert response.status_code == 409
        entries, _ = await bundle.audits.query(None, 1, 50)
        assert "distribution.retry_rejected" in [entry.action for entry in entries]


async def test_retry_by_non_owner_is_not_found(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        await seed_tenant(bundle, "t2", "emp2")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(bundle, task, state="failed", attempts=1)
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry", headers=auth("emp2", "t2")
        )
        assert response.status_code == 404


async def test_owner_mismatch_between_record_and_task_is_fail_closed(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(
            bundle, task, state="failed", attempts=1, owner="emp2"
        )
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry", headers=auth("emp1", "t1")
        )
        assert response.status_code == 404
        entries, _ = await bundle.audits.query(None, 1, 50)
        rejected = [
            entry for entry in entries if entry.action == "distribution.retry_rejected"
        ]
        assert rejected and rejected[0].payload["reason"] == "owner_mismatch"


async def test_auditor_cannot_list_or_retry(clock):
    async with make_client(clock) as (_app, bundle, client):
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        listed = await client.get(
            f"/api/v1/tasks/{task.id}/distributions",
            headers=auth("aud", "t1", "auditor"),
        )
        assert listed.status_code == 403
        retried = await client.post(
            "/api/v1/distributions/missing/retry",
            headers=auth("aud", "t1", "auditor"),
        )
        assert retried.status_code == 403


async def test_unknown_distribution_is_404(clock):
    async with make_client(clock) as (_app, _bundle, client):
        response = await client.post(
            "/api/v1/distributions/missing/retry", headers=auth("emp1", "t1")
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


def test_seed_now_is_deterministic():
    assert FIXED_NOW.year == 2026

async def test_file_sync_with_host_requires_matching_credential(clock):
    async with make_client(clock) as (app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        payload = code_dev_payload(
            distribution=[
                {
                    "kind": "file_sync",
                    "host": "git.example.com",
                    "path_prefix": "reports/2026",
                }
            ]
        )
        denied = await client.post(
            "/api/v1/tasks", json=payload, headers=auth("emp1", "t1")
        )
        assert denied.status_code == 400
        await register_credential(
            app,
            "emp1",
            CredentialPurpose.FILE_SYNC,
            "git.example.com",
            {"path_prefix": "reports"},
        )
        allowed = await client.post(
            "/api/v1/tasks", json=payload, headers=auth("emp1", "t1")
        )
        assert allowed.status_code == 201


async def test_tenant_admin_lists_same_tenant_distributions(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        await seed_record(bundle, task, state="delivered")
        response = await client.get(
            f"/api/v1/tasks/{task.id}/distributions",
            headers=auth("admin1", "t1", "tenant-admin"),
        )
        assert response.status_code == 200
        assert len(response.json()["data"]) == 1


async def test_tenant_admin_cannot_retry_another_users_distribution(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(bundle, task, state="failed", attempts=1)
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry",
            headers=auth("admin1", "t1", "tenant-admin"),
        )
        assert response.status_code == 404
        stored = await bundle.distributions.get(record.id)
        assert stored is not None and stored.state == "failed"


async def test_platform_admin_can_retry_failed_record(clock):
    async with make_client(clock) as (_app, bundle, client):
        await seed_tenant(bundle, "t1", "emp1")
        task = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
        record = await seed_record(bundle, task, state="failed", attempts=1)
        response = await client.post(
            f"/api/v1/distributions/{record.id}/retry",
            headers=auth("root", "platform", "platform-admin"),
        )
        assert response.status_code == 200
        assert response.json()["data"]["state"] == "distributing"
