"""E2E: 500-repo plan over the distributor API (preview/partial/retry/reconcile).

The real changeset service, vault, audit chain and distributor HTTP app run in
process; only the code host is a recording fake.  Preview must perform zero
writes, execute must track every repo independently, and reconcile must
converge without opening duplicates.
"""

from __future__ import annotations

import json

import httpx
from httpx import ASGITransport

from services.distributor.app import create_app
from services.distributor.config import DistributorSettings
from tests.unit.changeset.conftest import Clock, Stack

TOKEN = "e2e-distributor-token"
REPOS = tuple(f"org/service{i:03d}" for i in range(500))
FAILING = frozenset({"org/service007", "org/service088", "org/service499"})


class StatusSource:
    def __init__(self) -> None:
        self.calls = 0

    async def status(self, *, repo: str, pr_url: str) -> str | None:
        self.calls += 1
        if repo < "org/service250":
            return "merged"
        return "open"


def _yaml() -> str:
    repos = "\n".join(f"  - {repo}" for repo in REPOS)
    return (
        "version: v1\n"
        f"repos:\n{repos}\n"
        "base_branch: main\n"
        'head_branch_template: "tidal/{task_id}/{repo_name}"\n'
        "change_source: artifact:patch.diff\n"
        "draft: true\n"
        "max_targets: 500\n"
        "rate_limit_per_host: 10\n"
    )


def _settings() -> DistributorSettings:
    return DistributorSettings(service_token=TOKEN)


def _client(stack: Stack) -> httpx.AsyncClient:
    app = create_app(object(), _settings(), changesets=stack.service)  # type: ignore[arg-type]
    return httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def _headers(owner: str = "u-1") -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}", "X-Tidal-Owner": owner}


async def test_500_repo_preview_partial_retry_and_reconcile() -> None:
    stack = Stack(clock=Clock(), repos=REPOS, status_source=StatusSource())
    await stack.register_credential()
    stack.pusher.failing = set(FAILING)
    task = await stack.add_task()

    async with _client(stack) as client:
        created = await client.post(
            "/api/v1/distribution-plans",
            json={"owner_uid": "u-1", "task_id": task.id, "spec_yaml": _yaml()},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert created.status_code == 201, created.text
        data = created.json()["data"]
        plan_id = data["plan"]["plan_id"]
        preview = data["preview"]
        assert len(preview["entries"]) == 500
        assert preview["errors"] == 0
        assert preview["estimated_seconds"] == 50.0
        # Preview is read-only: no push/create-MR happened.
        assert stack.pusher.pushes == []

        executed = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/execute", headers=_headers()
        )
        assert executed.status_code == 200, executed.text
        report = executed.json()["data"]
        assert report["plan"]["state"] == "partial"
        assert (report["succeeded"], report["failed"], report["skipped"]) == (
            497,
            3,
            0,
        )
        assert {cs["repo"] for cs in report["changesets"] if cs["state"] == "failed"} == set(
            FAILING
        )
        assert all(
            cs["state"] in {"open", "failed"} for cs in report["changesets"]
        )
        pushed_repos = [push["repo"] for push in stack.pusher.pushes]
        assert len(pushed_repos) == 500

        # Retry exactly one repo; the other failed repos remain failed.
        failed = next(cs for cs in report["changesets"] if cs["repo"] == "org/service007")
        stack.pusher.failing = {"org/service088", "org/service499"}
        retried = await client.post(
            f"/api/v1/changesets/{failed['changeset_id']}/retry", headers=_headers()
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["data"]["state"] == "open"

        reconciled = await client.post(
            f"/api/v1/distribution-plans/{plan_id}/reconcile", headers=_headers()
        )
        assert reconciled.status_code == 200, reconciled.text
        reconcile_data = reconciled.json()["data"]
        assert reconcile_data["checked"] == 498
        assert reconcile_data["merged"] > 0
        assert reconcile_data["still_open"] > 0
        assert reconcile_data["errors"] == 0

        fetched = await client.get(
            f"/api/v1/distribution-plans/{plan_id}", headers=_headers()
        )
        assert fetched.status_code == 200
        assert len(fetched.json()["data"]["changesets"]) == 500

    # Audit remains a valid hash chain and never contains secret/patch material.
    assert await stack.audit.verify_chain() is True
    entries, _ = await stack.audit.query(None, 1, 5000)
    actions = {entry.action for entry in entries}
    assert {
        "distribution.plan_created",
        "changeset.previewed",
        "changeset.opened",
        "changeset.failed",
        "changeset.retried",
        "changeset.merged",
    } <= actions
    serialized = json.dumps([entry.payload for entry in entries])
    assert "git-secret" not in serialized
    assert "diff --git" not in serialized