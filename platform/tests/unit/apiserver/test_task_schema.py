"""T-03: discriminated TaskCreate schema and boundary validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.apiserver.schemas.tasks import TaskCreateAdapter
from tests.unit.apiserver.conftest import code_dev_payload, seed_tenant
from tidal.models import TaskType

VALID: dict[str, dict] = {
    "code_dev": {
        "task_type": "code_dev",
        "title": "dev",
        "params": {
            "repo_url": "https://github.com/e/r",
            "instruction": "fix",
        },
    },
    "code_eval": {
        "task_type": "code_eval",
        "title": "eval",
        "params": {
            "repo_url": "https://github.com/e/r",
            "eval_suite_uri": "s3://tidal-artifacts/t1/suite.json",
            "command": "pytest -q",
        },
    },
    "review": {
        "task_type": "review",
        "title": "review",
        "params": {
            "source_uri": "s3://tidal-artifacts/t1/code.diff",
            "rules": ["security"],
        },
    },
    "doc": {
        "task_type": "doc",
        "title": "doc",
        "params": {"input_uris": ["s3://tidal-artifacts/t1/a.md"], "doc_kind": "prd"},
    },
    "data": {
        "task_type": "data",
        "title": "data",
        "params": {
            "input_uris": ["s3://tidal-artifacts/t1/a.jsonl"],
            "transform": "dedup",
        },
    },
}


@pytest.mark.parametrize("task_type", list(VALID))
def test_valid_task_types(task_type):
    parsed = TaskCreateAdapter.validate_python(VALID[task_type])
    assert parsed.task_type is TaskType(task_type)
    assert parsed.priority == 50


def test_model_json_schema_is_generatable():
    schema = TaskCreateAdapter.json_schema()
    assert schema["discriminator"]["propertyName"] == "task_type"
    assert len(schema["oneOf"]) == 5


@pytest.mark.parametrize(
    "payload",
    [
        {"task_type": "code_dev", "title": "x"},
        {"task_type": "code_dev", "title": "", "params": {"repo_url": "https://x/y", "instruction": "i"}},
        {"task_type": "code_dev", "title": "x", "params": {"repo_url": "https://x/y", "instruction": "i"}, "priority": 101},
        {"task_type": "code_dev", "title": "x", "params": {"repo_url": "https://x/y", "instruction": "i"}, "id": "forged"},
        {"task_type": "code_dev", "title": "x", "params": {"repo_url": "https://x/y", "instruction": "i", "evil": 1}},
        {"task_type": "code_dev", "title": "x", "params": {"repo_url": "file:///etc/passwd", "instruction": "i"}},
        {"task_type": "code_dev", "title": "x", "params": {"repo_url": "https://x/y", "instruction": "i", "paths": ["../etc"]}},
        {"task_type": "doc", "title": "x", "params": {"input_uris": [], "doc_kind": "prd"}},
        {"task_type": "data", "title": "x", "params": {"input_uris": ["s3://tidal-artifacts/t1/a"], "transform": "dedup", "read_only": False}},
    ],
)
def test_invalid_payloads_rejected(payload):
    with pytest.raises(PydanticValidationError):
        TaskCreateAdapter.validate_python(payload)


async def test_pagination_limit_boundaries(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    ok = await client.get("/api/v1/tasks?limit=200", headers=auth("u1", "t1"))
    assert ok.status_code == 200
    over = await client.get("/api/v1/tasks?limit=201", headers=auth("u1", "t1"))
    assert over.status_code == 400
    assert over.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_cross_tenant_uri_rejected(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = {
        "task_type": "doc",
        "title": "cross tenant",
        "params": {
            "input_uris": ["s3://tidal-artifacts/other-tenant/a.md"],
            "doc_kind": "prd",
        },
    }
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400
    assert "tenant prefix" in response.json()["error"]["message"]


async def test_unknown_task_type_rejected(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = code_dev_payload()
    payload["task_type"] = "unknown"
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400

async def test_http_params_validated_by_task_create(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = {
        "task_type": "code_dev",
        "title": "bad params",
        "params": {"repo_url": "https://github.com/e/r"},
    }
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_naive_deadline_rejected(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = code_dev_payload(deadline="2026-11-21T00:00:00")
    response = await client.post(
        "/api/v1/tasks", json=payload, headers=auth("u1", "t1")
    )
    assert response.status_code == 400
    assert "timezone-aware" in response.json()["error"]["message"]
