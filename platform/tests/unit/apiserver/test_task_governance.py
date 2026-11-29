"""Submission persists server-resolved ABAC attributes (data level/project)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.schemas.templates import TemplateRecord
from services.apiserver.services.governance import resolve_data_level
from services.policy.bundle import PolicyData
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    code_dev_payload,
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.authz import Decision
from tidal.errors import ValidationError
from tidal.models import TaskType
from tidal.org import DataLevel

TEMPLATE_ID = "tpl-l3"


class AllowPolicy:
    mode = "shadow"

    def __init__(self) -> None:
        self.data = PolicyData(
            template_levels={TEMPLATE_ID: "L3"},
            template_projects={TEMPLATE_ID: "p-battery"},
        )

    async def decide(self, request, *, pep=None):  # noqa: ARG002 - protocol shape
        return Decision(allowed=True, policy_id="test", reason="ok")


def _template() -> TemplateRecord:
    return TemplateRecord(
        id=TEMPLATE_ID,
        scope="platform",
        tenant_id=None,
        name="l3-template",
        display_name="L3 template",
        task_type=TaskType.CODE_DEV,
        version=1,
        params_schema={"type": "object"},
        defaults={},
        artifact_schema=None,
        checkpoint_unit="none",
        est_cpu=2.0,
        est_mem_gb=4.0,
        est_duration_s=1800,
        trust_level="untrusted",
        description="",
        roles=[],
        zero_code=False,
        example_params={},
        artifacts=[],
        sensitivity="internal",
        is_active=True,
        created_by="root",
        created_at=FIXED_NOW,
    )


async def _seed(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "u1")
    tenant = await bundle.tenants.get("t1")
    assert tenant is not None
    await bundle.tenants.save(tenant.model_copy(update={"org_unit_id": "bu-1"}))
    await bundle.templates.save(_template())
    app = create_app(settings, bundle, policy_client=AllowPolicy())
    return settings, bundle, app


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_template_policy_level_and_project_are_persisted(clock):
    settings, bundle, app = await _seed(clock)
    payload = code_dev_payload(
        template_id=TEMPLATE_ID, reviewer_uid="reviewer-1"
    )
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/tasks",
            json=payload,
            headers=headers_for(settings, clock, "u1", "t1"),
        )
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.data_level is DataLevel.L3
    assert task.project_id == "p-battery"
    assert task.org_unit_id == "bu-1"


async def test_default_submission_stays_l2(clock):
    settings, bundle, app = await _seed(clock)
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(),
            headers=headers_for(settings, clock, "u1", "t1"),
        )
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.data_level is DataLevel.L2
    assert task.project_id is None
    assert task.org_unit_id == "bu-1"


def test_requested_level_cannot_downgrade_template_baseline():
    data = PolicyData(template_levels={TEMPLATE_ID: "L3"})
    assert resolve_data_level("L1", TEMPLATE_ID, data) is DataLevel.L3
    assert resolve_data_level("L4", TEMPLATE_ID, data) is DataLevel.L4
    assert resolve_data_level(None, TEMPLATE_ID, data) is DataLevel.L3


def test_invalid_level_fails_closed():
    with pytest.raises(ValidationError):
        resolve_data_level("L9", None, PolicyData())