"""E3-T7/T9: lease/approval/model-key API surfaces (envelope + auth)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI

from services.apiserver.auth.deps import get_current_user, require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.error_mapping import install_exception_handlers
from services.apiserver.routers import credentials as credentials_router
from services.apiserver.routers import model_keys as model_keys_router
from services.modelgateway.virtual_keys import VirtualKeyRegistry
from tidal.adapters.vault_lease import (
    MemoryApprovalPolicyRepo,
    MemoryApprovalRepo,
    MemoryLeaseRepo,
)
from tidal.errors import ForbiddenError
from tidal.lease import ApprovalService, LeaseService, SensitiveCredentialPolicy

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
CRED = "cred-1"
TASK = "task-1"

ADMIN = Principal(uid="admin-1", tenant_id="tenant-1", role="tenant-admin")
EMPLOYEE = Principal(uid="u-1", tenant_id="tenant-1", role="employee")
OTHER = Principal(uid="u-2", tenant_id="tenant-1", role="employee")
SERVICE = Principal(
    uid="svc-runner", tenant_id="tenant-1", role="employee", service="runner"
)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def build_app(*, principal=EMPLOYEE):
    clock = Clock()
    lease_repo = MemoryLeaseRepo()
    lease_service = LeaseService(lease_repo, clock=clock, max_ttl_s=3600)
    policies = MemoryApprovalPolicyRepo()
    approvals = MemoryApprovalRepo()
    approval_service = ApprovalService(
        policies, approvals, clock=clock, approval_ttl_s=600
    )
    registry = VirtualKeyRegistry(clock=clock)

    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(credentials_router.router, prefix="/api/v1")
    app.include_router(model_keys_router.router)
    app.state.lease_service = lease_service
    app.state.approval_service = approval_service
    app.state.virtual_key_registry = registry
    app.dependency_overrides[get_current_user] = lambda: principal

    def _require_service():
        if principal.service is None:
            raise ForbiddenError("a service token is required")
        return principal

    app.dependency_overrides[require_service] = _require_service
    return app, lease_service, approval_service, policies, registry


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api.test"
    )


async def make_lease(service: LeaseService, *, owner="u-1", task=TASK):
    return await service.issue(CRED, task_id=task, owner_uid=owner, ttl_s=100)


@pytest.mark.asyncio
async def test_lease_list_and_renew_are_owner_scoped():
    app, service, _, _, _ = build_app(principal=EMPLOYEE)
    lease = await make_lease(service)
    async with client(app) as api:
        listed = await api.get(f"/api/v1/credentials/{CRED}/leases")
        renewed = await api.post(
            f"/api/v1/credentials/{CRED}/leases/{lease.lease_id}/renew"
        )
    assert listed.status_code == 200
    assert listed.json()["success"] is True
    assert [row["lease_id"] for row in listed.json()["data"]] == [lease.lease_id]
    assert renewed.status_code == 200
    assert renewed.json()["data"]["renew_count"] == 1

    other_app, other_service, _, _, _ = build_app(principal=OTHER)
    foreign = await make_lease(other_service, owner="u-1")
    async with client(other_app) as api:
        denied = await api.post(
            f"/api/v1/credentials/{CRED}/leases/{foreign.lease_id}/renew"
        )
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_lease_list_hides_other_owners_and_503_without_service():
    app, service, _, _, _ = build_app(principal=OTHER)
    await make_lease(service, owner="u-1")
    async with client(app) as api:
        listed = await api.get(f"/api/v1/credentials/{CRED}/leases")
    assert listed.json()["data"] == []

    bare = FastAPI()
    install_exception_handlers(bare)
    bare.include_router(credentials_router.router, prefix="/api/v1")
    bare.dependency_overrides[get_current_user] = lambda: EMPLOYEE
    async with client(bare) as api:
        missing = await api.get(f"/api/v1/credentials/{CRED}/leases")
    assert missing.status_code == 503


@pytest.mark.asyncio
async def test_revoke_prefix_requires_admin_and_returns_count():
    app, service, _, _, _ = build_app(principal=ADMIN)
    await make_lease(service, owner="u-9")
    async with client(app) as api:
        response = await api.post(
            "/api/v1/credentials/leases/revoke-prefix",
            json={"owner_uid": "u-9", "reason": "offboarding"},
        )
    assert response.status_code == 200
    assert response.json()["data"]["revoked"] == 1

    employee_app, _, _, _, _ = build_app(principal=EMPLOYEE)
    async with client(employee_app) as api:
        denied = await api.post(
            "/api/v1/credentials/leases/revoke-prefix",
            json={"owner_uid": "u-9", "reason": "offboarding"},
        )
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_approval_request_and_admin_decision():
    app, _, _, policies, _ = build_app(principal=EMPLOYEE)
    await policies.save(
        SensitiveCredentialPolicy(credential_id=CRED, requires_approval=True)
    )
    async with client(app) as api:
        requested = await api.post(
            f"/api/v1/credentials/{CRED}/approval",
            json={
                "action": "request",
                "task_id": TASK,
                "reason": "prod hotfix",
                "ttl_s": 60,
            },
        )
    assert requested.status_code == 201
    approval_id = requested.json()["data"]["approval_id"]

    # The approval lives in this app's repo; switch the caller to an admin.
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    async with client(app) as api:
        approved = await api.post(
            f"/api/v1/credentials/{CRED}/approval",
            json={"action": "approve", "approval_id": approval_id},
        )
        rejected_self = await api.post(
            f"/api/v1/credentials/{CRED}/approval",
            json={
                "action": "request",
                "task_id": "task-2",
                "reason": "again",
                "ttl_s": 60,
            },
        )
    assert approved.status_code == 200
    assert approved.json()["data"]["status"] == "approved"
    assert rejected_self.status_code == 201


@pytest.mark.asyncio
async def test_model_key_issue_requires_service_identity_and_returns_once():
    app, _, _, _, registry = build_app(principal=SERVICE)
    root = await registry.issue_root(owner_uid="ops", ttl_s=3600)
    tenant = await registry.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="tenant-admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=1200,
    )
    async with client(app) as api:
        issued = await api.post(
            "/internal/v1/model-keys",
            json={
                "parent_token": tenant.token,
                "tenant_id": "tenant-1",
                "task_id": TASK,
                "owner_uid": "u-1",
                "ttl_s": 600,
                "allowed_models": ["m1"],
                "budget": 100,
            },
        )
    assert issued.status_code == 201
    data = issued.json()["data"]
    assert data["key"]["tier"] == "task"
    assert data["token"].startswith("tvk_")
    assert data["key"]["allowed_models"] == ["m1"]
    assert "token" not in data["key"]

    employee_app, _, _, _, employee_registry = build_app(principal=EMPLOYEE)
    employee_root = await employee_registry.issue_root(owner_uid="ops", ttl_s=3600)
    employee_tenant = await employee_registry.issue_tenant(
        parent_token=employee_root.token,
        tenant_id="tenant-1",
        owner_uid="tenant-admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=1200,
    )
    async with client(employee_app) as api:
        denied = await api.post(
            "/internal/v1/model-keys",
            json={
                "parent_token": employee_tenant.token,
                "tenant_id": "tenant-1",
                "task_id": TASK,
                "owner_uid": "u-1",
                "ttl_s": 60,
                "allowed_models": ["m1"],
            },
        )
    assert denied.status_code == 403