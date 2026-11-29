"""Workflow submission contract: catalogue, params_schema, clearance, batch."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from services.apiserver.template_support import get_workflow_catalog
from tests.unit.apiserver.conftest import seed_tenant
from tidal.org import DataLevel

_AGENT_RUNTIME = Path(__file__).resolve().parents[4] / "agent-runtime"
if str(_AGENT_RUNTIME) not in sys.path:
    sys.path.insert(0, str(_AGENT_RUNTIME))


def _example(workflow_id: str) -> dict:
    catalog = get_workflow_catalog()
    return dict(catalog.entry(catalog.get(workflow_id))["example_params"])


def _workflow_payload(
    workflow_id: str,
    *,
    task_type: str | None = None,
    params: dict | None = None,
    **overrides,
) -> dict:
    catalog = get_workflow_catalog()
    workflow = catalog.get(workflow_id)
    payload = {
        "task_type": task_type or workflow.task_type.value,
        "title": f"run {workflow_id}",
        "workflow_id": workflow_id,
        "params": params if params is not None else _example(workflow_id),
    }
    payload.update(overrides)
    return payload


async def _submit(client, headers, payload):
    return await client.post("/api/v1/tasks", json=payload, headers=headers)


# -- catalogue -------------------------------------------------------------


async def test_workflow_catalogue_lists_135_story_definitions(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    unauth = await client.get("/api/v1/workflows")
    assert unauth.status_code == 401
    response = await client.get("/api/v1/workflows?limit=200", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["total"] >= 135
    ids = {row["id"] for row in body["data"]}
    assert {"US-333", "US-401", "code-review-mr"} <= ids
    row = next(item for item in body["data"] if item["id"] == "US-333")
    assert row["params_schema"]["type"] == "object"
    assert row["clearance"] == "L2"
    assert row["distribution_kinds"]


async def test_workflow_detail_filters_by_task_type(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    response = await client.get(
        "/api/v1/workflows?task_type=data&limit=200", headers=headers
    )
    assert response.status_code == 200
    assert response.json()["data"]
    assert all(row["task_type"] == "data" for row in response.json()["data"])
    detail = await client.get("/api/v1/workflows/US-333", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["data"]["id"] == "US-333"
    missing = await client.get("/api/v1/workflows/US-999", headers=headers)
    assert missing.status_code == 404


# -- workflow submit -------------------------------------------------------


async def test_submit_workflow_persists_params_floor_and_distribution(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(
        client, auth("u1", "t1"), _workflow_payload("US-333")
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["workflow_id"] == "US-333"
    assert data["clearance"] == "L2"
    assert data["data_level"] == "L2"
    stored = await bundle.tasks.get(data["id"])
    assert stored is not None
    assert stored.params["workflow_id"] == "US-333"
    kinds = {target["kind"] for target in stored.params["distribution"]}
    assert kinds == {"console", "file_sync"}
    assert stored.clearance == "L2"


async def test_submit_workflow_rejects_unknown_and_mismatched_type(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    unknown = await _submit(
        client,
        headers,
        {
            "task_type": "data",
            "title": "unknown",
            "workflow_id": "US-999",
            "params": {},
        },
    )
    assert unknown.status_code == 404
    mismatch = await _submit(
        client, headers, _workflow_payload("US-333", task_type="doc")
    )
    assert mismatch.status_code == 400
    assert "does not match workflow" in mismatch.json()["error"]["message"]


async def test_submit_workflow_validates_params_schema(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(
        client,
        auth("u1", "t1"),
        _workflow_payload("US-333", params={"horizon_days": 3}),
    )
    assert response.status_code == 400
    assert "params_schema" in response.json()["error"]["message"]


async def test_submit_workflow_rejects_template_and_workflow_together(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    payload = _workflow_payload("US-333", template_id="tpl-x")
    response = await _submit(client, auth("u1", "t1"), payload)
    assert response.status_code == 400


# -- clearance -------------------------------------------------------------


async def test_l3_workflow_cannot_be_downgraded_to_l2(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    payload = _workflow_payload("US-401", data_level="L2")
    response = await _submit(client, headers, payload)
    assert response.status_code == 400
    assert "must not be lower" in response.json()["error"]["message"]


async def test_l3_workflow_requires_independent_reviewer(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    missing = await _submit(client, headers, _workflow_payload("US-401"))
    assert missing.status_code == 400
    assert "independent reviewer" in missing.json()["error"]["message"]

    same = await _submit(
        client, headers, _workflow_payload("US-401", reviewer_uid="u1")
    )
    assert same.status_code == 400
    assert "reviewer other than the owner" in same.json()["error"]["message"]

    ok = await _submit(
        client, headers, _workflow_payload("US-401", reviewer_uid="rev-1")
    )
    assert ok.status_code == 201, ok.text
    task = await bundle.tasks.get(ok.json()["data"]["id"])
    assert task is not None
    assert task.clearance == "L3"
    assert task.data_level is DataLevel.L3
    assert task.reviewer_uid == "rev-1"


async def test_l4_workflow_is_console_only_and_requires_reviewer(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    missing = await _submit(client, headers, _workflow_payload("US-315"))
    assert missing.status_code == 400
    assert "independent reviewer" in missing.json()["error"]["message"]
    response = await _submit(
        client,
        headers,
        _workflow_payload("US-315", reviewer_uid="rev-1", data_level="L4"),
    )
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.clearance == "L4"
    assert task.data_level is DataLevel.L4
    assert {target["kind"] for target in task.params["distribution"]} == {"console"}


async def test_tenant_owner_is_default_reviewer_when_submitter_differs(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "owner-1")
    response = await _submit(
        client, auth("u1", "t1"), _workflow_payload("US-401")
    )
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None and task.reviewer_uid == "owner-1"


async def test_high_clearance_reviewer_resolves_from_org_memberships(
    client, app, bundle, auth
):
    from datetime import timedelta

    from tidal.org import Membership, OrgKind, OrgUnit

    await seed_tenant(bundle, "t1", "u1")
    directory = app.state.org_directory
    now = bundle.clock()
    await directory.save(
        OrgUnit(
            id="dept-a",
            kind=OrgKind.DEPT,
            name="Platform",
            path="group/bu/dept-a",
            parent_id="bu",
        )
    )
    for uid, title in (("u1", "工程师"), ("u-review", "数据 owner")):
        await directory.save_membership(
            Membership(
                uid=uid,
                org_unit_id="dept-a",
                title=title,
                valid_from=now - timedelta(days=1),
            )
        )

    response = await _submit(
        client, auth("u1", "t1"), _workflow_payload("US-401")
    )
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.reviewer_uid == "u-review"


async def test_workflow_submit_audit_records_clearance_and_workflow(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    response = await _submit(
        client,
        auth("u1", "t1"),
        _workflow_payload("US-401", reviewer_uid="rev-1"),
    )
    task_id = response.json()["data"]["id"]
    entries, _ = await bundle.audits.query(None, 1, 50)
    submitted = [
        entry
        for entry in entries
        if entry.action == "task.submitted" and entry.target == f"task:{task_id}"
    ]
    assert submitted
    payload = submitted[0].payload
    assert payload["workflow_id"] == "US-401"
    assert payload["clearance"] == "L3"
    assert payload["reviewer_uid"] == "rev-1"


# -- legacy adapter --------------------------------------------------------


async def test_legacy_template_stores_runtime_handler_contract(
    client, bundle, auth
):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    listing = (await client.get("/api/v1/templates", headers=headers)).json()["data"]
    prd = next(row for row in listing if row["name"] == "prd-structure")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "doc",
            "title": "prd",
            "template_id": prd["id"],
            "params": {"input_uris": ["s3://tidal-artifacts/t1/notes.md"]},
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    params = response.json()["data"]["params"]
    from tidal_runtime.handlers.doc.params import DocParams
    from tidal_runtime.main import legacy_handler_params

    # The persisted row keeps the original business snapshot; the sandbox
    # strips envelope keys before HandlerParams(extra="forbid").
    DocParams.model_validate(legacy_handler_params(params))  # contract check


def test_legacy_adapter_matches_runtime_params_for_every_task_type():
    from tidal_runtime.handlers.code_dev.params import CodeDevParams
    from tidal_runtime.handlers.code_eval.params import CodeEvalParams
    from tidal_runtime.handlers.data.params import DataParams
    from tidal_runtime.handlers.doc.params import DocParams
    from tidal_runtime.handlers.review.params import ReviewParams

    from services.apiserver.handler_contract import adapt_handler_params

    cases = {
        "doc": (
            {
                "input_uris": ["s3://tidal-artifacts/t1/a.md"],
                "doc_kind": "prd",
                "output_format": "both",
                "language": "zh-CN",
            },
            DocParams,
        ),
        "data": (
            {
                "input_uris": ["s3://tidal-artifacts/t1/a.jsonl"],
                "transform": "dedup",
                "output_format": "jsonl",
                "read_only": True,
            },
            DataParams,
        ),
        "review": (
            {
                "source_uri": "s3://tidal-artifacts/t1/a.diff",
                "rules": ["sast"],
                "output_format": "both",
            },
            ReviewParams,
        ),
        "code_dev": (
            {
                "repo_url": "https://github.com/e/r",
                "ref": "main",
                "paths": ["src/app.py"],
                "instruction": "add tests",
            },
            CodeDevParams,
        ),
        "code_eval": (
            {
                "repo_url": "https://github.com/e/r",
                "ref": "main",
                "eval_suite_uri": "s3://tidal-artifacts/t1/suite.jsonl",
                "command": "pytest -q",
            },
            CodeEvalParams,
        ),
    }
    for task_type, (params, model) in cases.items():
        adapted = adapt_handler_params(task_type, params)
        model.model_validate(adapted)


# -- batch / matrix --------------------------------------------------------


async def test_batch_matrix_expands_to_linked_children(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = _workflow_payload(
        "US-333",
        batch={"matrix": {"horizon_days": [7, 14], "cross_bu_visible": [True]}},
    )
    response = await _submit(client, auth("u1", "t1"), payload)
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["batch_size"] == 2
    assert len(data["tasks"]) == 2
    assert {task["batch_index"] for task in data["tasks"]} == {0, 1}
    assert {task["batch_id"] for task in data["tasks"]} == {data["batch_id"]}
    horizons = sorted(
        task["params"]["horizon_days"] for task in data["tasks"]
    )
    assert horizons == [7, 14]
    for task in data["tasks"]:
        stored = await bundle.tasks.get(task["id"])
        assert stored is not None
        assert stored.batch_size == 2
        assert stored.clearance == "L2"


async def test_batch_is_all_or_nothing(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = _workflow_payload(
        "US-333", batch={"matrix": {"horizon_days": [7, 3]}}
    )
    response = await _submit(client, auth("u1", "t1"), payload)
    assert response.status_code == 400
    tasks, total = await bundle.tasks.list("t1", None, 1, 10)
    assert total == 0 and tasks == []
    assert (await bundle.queue.depth())["__global__"] == 0


async def test_batch_requires_workflow_or_template(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "data",
            "title": "batch without entry",
            "params": {},
            "batch": {"items": [{}]},
        },
        headers=auth("u1", "t1"),
    )
    assert response.status_code == 400


async def test_batch_idempotent_replay_returns_all_children(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = _workflow_payload(
        "US-333", batch={"items": [{"horizon_days": 7}, {"horizon_days": 14}]}
    )
    headers = {**auth("u1", "t1"), "Idempotency-Key": "batch-key-123"}
    first = await client.post("/api/v1/tasks", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    replay = await client.post("/api/v1/tasks", json=payload, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json()["data"]["batch_id"] == first.json()["data"]["batch_id"]
    assert len(replay.json()["data"]["tasks"]) == 2


@pytest.mark.parametrize("bad", [{"items": None}, {"matrix": {}}])
def test_batch_spec_rejects_empty_shapes(bad):
    from services.apiserver.schemas.tasks import BatchSpec

    with pytest.raises(ValueError):
        BatchSpec(**bad)