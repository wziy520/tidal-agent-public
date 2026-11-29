"""E2E distribution chain: terminal hook -> distributor -> notifier -> audit.

Docker-free: the fake git host and in-app notifier are wiring fakes, while the
planner, executor, vault, notifier dispatcher and audit chain are the real
service/domain components.
"""

from __future__ import annotations

import json

from tests.e2e.conftest import (
    CODE_DEV_PARAMS,
    auth_headers,
    client_for,
    login,
    register_credential,
    run_to_success,
    submit_queued,
)
from tidal.distribution import DistributionRecord, DistributionTarget
from tidal.statemachine import TaskState

GIT_HOST = "git.example.com"
GIT_SCOPE = {"repo": "org/repo", "branch": "feature/*"}
TARGET = {
    "kind": "git_push",
    "host": GIT_HOST,
    "repo": "org/repo",
    "branch": "feature/x",
}


def _params(target: dict | None = None) -> dict:
    return {**CODE_DEV_PARAMS, "distribution": [target or TARGET]}


async def test_completion_delivers_push_notifies_owner_and_audits(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api, "u1")
        credential = await register_credential(api, token)
        assert credential["status"] == "active"
        assert "secret" not in credential
        task_id = await submit_queued(api, token, params=_params())
        await run_to_success(stack, task_id)

        task = await stack.task_repo.get(task_id)
        assert task is not None and task.state is TaskState.SUCCEEDED

        records = await stack.distribution_store.list_by_task(task_id)
        assert len(records) == 1
        record = records[0]
        assert record.state == "delivered"
        assert record.owner_uid == "u1"
        assert record.result_ref == stack.git_host.commit_sha
        assert record.target.repo == "org/repo"

        push = stack.git_host.pushes[0]
        assert push["base_sha"] == "base-sha"
        assert push["secret"] == b"git-secret-0123456789"

        listed = await api.get(
            f"/api/v1/tasks/{task_id}/distributions", headers=auth_headers(token)
        )
        assert listed.status_code == 200, listed.text
        items = listed.json()["data"]
        assert [(item["state"], item["result_ref"]) for item in items] == [
            ("delivered", stack.git_host.commit_sha)
        ]

        events = [item.event for item in await stack.inapp_store.list("u1")]
        assert "task.succeeded" in events
        assert "distribution.delivered" in events
        assert await stack.inapp_store.list("someone-else") == []

        assert await stack.audit.verify_chain() is True
        entries, _ = await stack.audit.query(None, 1, 300)
        actions = {entry.action for entry in entries}
        assert {
            "credential.register",
            "credential.use",
            "distribution.planned",
            "distribution.started",
            "distribution.delivered",
        } <= actions
        serialized = json.dumps([entry.payload for entry in entries])
        assert "git-secret-0123456789" not in serialized


async def test_non_fast_forward_falls_back_to_merge_request(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api, "u1")
        await register_credential(api, token)
        stack.git_host.conflict = True
        task_id = await submit_queued(api, token, params=_params())
        await run_to_success(stack, task_id)

        records = await stack.distribution_store.list_by_task(task_id)
        assert len(records) == 1
        record = records[0]
        assert record.state == "conflict_mr"
        assert record.result_ref == stack.git_host.mr_url
        assert record.error is None
        assert len(stack.git_host.pushes) == 1
        assert stack.git_host.merge_requests[0]["source_branch"].startswith(
            f"tidal/{task_id[:8]}"
        )
        events = [item.event for item in await stack.inapp_store.list("u1")]
        assert "distribution.conflict_mr" in events
        assert await stack.audit.verify_chain() is True


async def test_cross_user_distribution_fails_closed(stack) -> None:
    async with client_for(stack.apiserver) as api:
        owner_token, _ = await login(api, "u1")
        other_token, _ = await login(api, "u2")
        await register_credential(api, owner_token)

        rejected = await api.post(
            "/api/v1/tasks",
            json={
                "task_type": "code_dev",
                "title": "steal the credential",
                "params": _params(),
                "est_cpu": 2.0,
                "est_mem_gb": 4.0,
                "est_duration_s": 600,
            },
            headers=auth_headers(other_token),
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"

        task_id = await submit_queued(api, other_token)
        await run_to_success(stack, task_id)
        now = stack.clock.now()
        tampered = DistributionRecord(
            id="tampered-record",
            task_id=task_id,
            owner_uid="u1",
            target=DistributionTarget.model_validate(TARGET),
            created_at=now,
            updated_at=now,
        )
        await stack.distribution_store.save(tampered)
        failed = await stack.distributor.retry(tampered.id)

        assert failed.state == "failed"
        assert "owner binding mismatch" in (failed.error or "")
        assert stack.git_host.pushes == []
        events = [item.event for item in await stack.inapp_store.list("u1")]
        assert "distribution.failed" in events
        assert await stack.audit.verify_chain() is True

async def test_platform_admin_revokes_owner_credential(stack) -> None:
    async with client_for(stack.apiserver) as api:
        owner_token, _ = await login(api, "u1")
        other_token, _ = await login(api, "u2")
        admin_token, _ = await login(api, "admin", role="platform-admin")
        credential = await register_credential(api, owner_token)

        denied = await api.delete(
            f"/api/v1/credentials/{credential['id']}",
            headers=auth_headers(other_token),
        )
        assert denied.status_code == 403

        revoked = await api.delete(
            f"/api/v1/credentials/{credential['id']}",
            headers=auth_headers(admin_token),
        )
        assert revoked.status_code == 200, revoked.text

        listed = await api.get("/api/v1/credentials", headers=auth_headers(owner_token))
        assert listed.json()["data"][0]["status"] == "revoked"


async def test_notification_preferences_fan_out_across_channels(stack) -> None:
    async with client_for(stack.apiserver) as api:
        token, _ = await login(api, "u1")
        await register_credential(api, token)
        updated = await api.put(
            "/api/v1/notifications/preferences",
            json={
                "channels": ["inapp", "email"],
                "events": ["task.succeeded"],
                "email": "u1@example.com",
            },
            headers=auth_headers(token),
        )
        assert updated.status_code == 200, updated.text

        task_id = await submit_queued(api, token, params=_params())
        await run_to_success(stack, task_id)

    records = await stack.distribution_store.list_by_task(task_id)
    assert records[0].state == "delivered"
    email_calls = stack.services.channels["email"].calls
    assert [call["event"] for call in email_calls] == ["task.succeeded"]
    assert email_calls[0]["uid"] == "u1"
    inapp_events = [item.event for item in await stack.inapp_store.list("u1")]
    assert inapp_events == ["task.succeeded"]