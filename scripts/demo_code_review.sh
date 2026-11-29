#!/usr/bin/env bash
# Code Review wedge end-to-end demo (Spec 15 §4).
#
#   ./scripts/demo_code_review.sh
#
# Runs the real control-plane services on in-memory infrastructure (no
# PG/Redis/K8s needed): submit a review task -> scheduler/runner execute it ->
# artifact lands in the autonomous review queue -> a human adopts it -> the
# distributor builds a merge request (MR-only) -> feedback -> adoption/value/
# showback metrics.  The benchmark tenant is the platform R&D team
# (uid ``platform-rd``), matching product decision Q16 (dogfood first).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLATFORM="${ROOT}/platform"

if [[ ! -x "${PLATFORM}/.venv/bin/python" ]]; then
  echo "error: ${PLATFORM}/.venv is missing (create it with python3 -m venv .venv)" >&2
  exit 1
fi

cd "${PLATFORM}"
exec .venv/bin/python - <<'PY'
"""End-to-end code-review wedge (memory infrastructure, real services)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

PLATFORM = Path.cwd()
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import httpx  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from services.wiring.memory_stack import build_memory_stack  # noqa: E402
from tidal.statemachine import TaskState  # noqa: E402

GIT_HOST = "git.example.com"
GIT_REPO = "org/demo"
GIT_BRANCH = "main"


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"demo failed: {message}")


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def login(api: AsyncClient, uid: str, role: str = "employee",
                tenant_id: str | None = None) -> tuple[str, str]:
    payload: dict[str, object] = {"uid": uid, "role": role}
    if tenant_id is not None:
        payload["tenant_id"] = tenant_id
    response = await api.post("/api/v1/auth/dev-token", json=payload)
    expect(response.status_code == 200, f"dev-token {response.text}")
    token = response.json()["data"]["token"]
    me = await api.get("/api/v1/auth/me", headers=auth(token))
    expect(me.status_code == 200, f"auth/me {me.text}")
    return token, me.json()["data"]["tenant_id"]


async def admit(stack, task_id: str) -> None:
    for _ in range(4):
        await stack.run_watchdog()
        report = await stack.run_scheduler()
        if task_id in report.dispatched:
            return
    raise SystemExit(f"demo failed: task {task_id} was never admitted")


async def run_to_success(stack, task_id: str) -> None:
    await admit(stack, task_id)
    outcome = await stack.mark_job_running(task_id)
    expect(outcome is not None, "runner did not observe RUNNING")
    await stack.write_manifest(task_id)
    outcome = await stack.complete_job(task_id, exit_code=0)
    expect(outcome is not None, "runner did not observe completion")
    task = await stack.task_repo.get(task_id)
    expect(task is not None and task.state is TaskState.SUCCEEDED, "task not SUCCEEDED")


async def main() -> None:
    stack = build_memory_stack(force_open=True)
    period = stack.clock.now().strftime("%Y-%m")
    summary: dict[str, object] = {}

    async with AsyncClient(
        transport=ASGITransport(app=stack.apiserver), base_url="http://demo"
    ) as api:
        # -- benchmark tenant (platform R&D team) + owner credential ---------
        token, tenant_id = await login(api, "platform-rd")
        summary["tenant_id"] = tenant_id
        credential = await api.post(
            "/api/v1/credentials",
            headers=auth(token),
            json={
                "purpose": "git_push",
                "host": GIT_HOST,
                "scope": {"repo": GIT_REPO, "branch": GIT_BRANCH},
                "secret": "demo-git-token-0123456789",
            },
        )
        expect(credential.status_code == 201, f"credential {credential.text}")

        # -- submit the code review task -------------------------------------
        submit = await api.post(
            "/api/v1/tasks",
            headers=auth(token),
            json={
                "task_type": "review",
                "title": "[code-review] MR !42: fix scheduler retry",
                "params": {
                    "source_uri": (
                        f"s3://tidal-artifacts/{tenant_id}/demo/mr-42.diff"
                    ),
                    "rules": ["bug", "security", "style"],
                    "output_format": "both",
                    # Held back until a human adopts (no pre-review delivery).
                    "adoption_distribution": [
                        {
                            "kind": "git_push",
                            "host": GIT_HOST,
                            "repo": GIT_REPO,
                            "branch": GIT_BRANCH,
                            "create_mr": True,
                            "mr_title": "TidalAgent code review: MR !42",
                        }
                    ],
                },
            },
        )
        expect(submit.status_code in {200, 201}, f"submit {submit.text}")
        task_id = submit.json()["data"]["id"]
        summary["task_id"] = task_id
        print(f"[1/7] submitted review task {task_id} (tenant {tenant_id})")

        # -- execute (scheduler -> runner -> artifact) -----------------------
        await run_to_success(stack, task_id)
        print("[2/7] task executed and SUCCEEDED with an artifact manifest")

        queue = await api.get("/api/v1/review/queue", headers=auth(token))
        expect(queue.status_code == 200, f"queue {queue.text}")
        cards = queue.json()["data"]
        expect(queue.json()["meta"]["total"] == 1, "expected exactly one review card")
        card = cards[0]
        expect(card["task_id"] == task_id, "review card points at another task")
        summary["review_card"] = {
            "risk_level": card["risk_level"],
            "diff_summary": card["diff_summary"],
            "state": card["state"],
        }
        print(f"[3/7] review queue card ready (risk={card['risk_level']})")

        detail = await api.get(f"/api/v1/review/{task_id}", headers=auth(token))
        expect(detail.status_code == 200, f"detail {detail.text}")
        expect(detail.json()["data"]["steps"], "detail has no lifecycle steps")

        # Protected branch: the distributor must open an MR, never force-push.
        stack.git_host.conflict = True
        adopt = await api.post(
            f"/api/v1/review/{task_id}/adopt", headers=auth(token)
        )
        expect(adopt.status_code == 200, f"adopt {adopt.text}")
        distribution = adopt.json()["data"]["distribution"]
        expect(len(distribution) == 1, f"expected one distribution, got {distribution}")
        record = distribution[0]
        expect(record["state"] == "conflict_mr", f"expected MR, got {record['state']}")
        expect(
            "/merge_requests/" in str(record.get("result_ref")),
            f"missing MR url: {record.get('result_ref')}",
        )
        summary["merge_request"] = record["result_ref"]
        print(f"[4/7] adopted -> MR created: {record['result_ref']}")

        feedback = await api.post(
            f"/api/v1/tasks/{task_id}/feedback",
            headers=auth(token),
            json={
                "time_saved_hours": 1.2,
                "quality_rating": 5,
                "usefulness": 4,
                "suggestions": "keep flagging retry/backoff edge cases",
            },
        )
        expect(feedback.status_code == 201, f"feedback {feedback.text}")
        print("[5/7] user feedback stored (1.2h saved, quality 5)")

        adoption = await api.get(
            f"/api/v1/metrics/adoption?period={period}", headers=auth(token)
        )
        expect(adoption.status_code == 200, f"adoption {adoption.text}")
        adoption_data = adoption.json()["data"]
        expect(adoption_data["adoption_rate"] == 1.0, "adoption rate should be 1.0")
        value = await api.get(
            f"/api/v1/metrics/value?period={period}", headers=auth(token)
        )
        expect(value.status_code == 200, f"value {value.text}")
        value_data = value.json()["data"]
        expect(value_data["hours_saved"] == 1.2, "feedback must override coefficient")
        summary["adoption_rate"] = adoption_data["adoption_rate"]
        summary["hours_saved"] = value_data["hours_saved"]
        print(
            "[6/7] metrics: adoption_rate="
            f"{adoption_data['adoption_rate']} hours_saved={value_data['hours_saved']} "
            f"quality_avg={value_data['quality_avg']}"
        )

        # -- showback (department/tenant dashboard) --------------------------
        admin_token, _tenant = await login(
            api, "platform-rd-admin", role="platform-admin", tenant_id=tenant_id
        )
        showback = await api.get(
            f"/api/v1/metrics/showback?period={period}", headers=auth(admin_token)
        )
        expect(showback.status_code == 200, f"showback {showback.text}")
        rows = showback.json()["data"]["rows"]
        expect(len(rows) == 1 and rows[0]["tenant_id"] == tenant_id, "showback row")
        summary["showback"] = {
            "tasks": rows[0]["task_count"],
            "adoption_rate": rows[0]["adoption_rate"],
            "hours_saved": rows[0]["hours_saved"],
        }
        print(f"[7/7] showback: {json.dumps(summary['showback'], sort_keys=True)}")

    print("\nDEMO OK: submit -> execute -> review queue -> adopt -> MR -> feedback -> metrics")
    print(json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
PY