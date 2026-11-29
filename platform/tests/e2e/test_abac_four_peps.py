"""E2E: the four ABAC decision points all deny end-to-end.

PEP-1 task admission (HTTP), PEP-2 runner placement (HTTP), PEP-3 credential
use (vault) and PEP-4 egress (runner) each run with a real PolicyClient in
enforce mode; a deny must stop the action before any side effect.
"""

from __future__ import annotations

import base64
from datetime import timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app as create_api_app
from services.apiserver.repository.memory import memory_bundle
from services.policy.client import PolicyClient
from services.policy.pdp import OpaStylePDP
from services.runner.app import RunnerServices
from services.runner.app import create_app as create_runner_app
from services.runner.auth import TokenValidator
from services.runner.config import RunnerSettings
from services.runner.jobs import JobControlService
from services.runner.launcher import KubernetesJobLauncher
from services.runner.namespace_pool import (
    KubernetesNamespaceProvisioner,
    NamespacePool,
    PooledNamespacePool,
)
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.sandbox import SandboxPreflight
from tests.conftest import make_task
from tests.unit.apiserver.conftest import (
    FixedClock,
    code_dev_payload,
    headers_for,
    make_settings,
)
from tests.unit.runner.conftest import FakeK8sGateway
from tidal.adapters.memory import MemoryAuditRepo, MemoryTaskRepo
from tidal.adapters.vault import (
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    TaskWindow,
    Vault,
)
from tidal.adapters.vault_lease import MemoryLeaseRepo
from tidal.authz import Decision, Operations
from tidal.distribution import CredentialPurpose
from tidal.errors import ForbiddenError
from tidal.lease import LeaseService
from tidal.models import TaskType, Tenant, TenantQuota
from tidal.org import DataLevel, PrincipalAttributes
from tidal.statemachine import TaskState
from tidal.tenancy import NamespacePoolConfig

RUNNER_SECRET = "runner-pep-secret-0123456789"
IMAGE = "registry.internal/tidal/agent-runtime@sha256:" + "c" * 64
KEY = base64.b64encode(b"\x22" * 32).decode()


class OperationEngine:
    """Deny a configurable set of operations; everything else is allowed."""

    def __init__(self, denied: set[str], reason: str = "policy_denied") -> None:
        self.denied = denied
        self.reason = reason
        self.operations: list[str] = []

    async def decide(self, request) -> Decision:  # noqa: ANN001
        self.operations.append(request.operation)
        if request.operation in self.denied:
            return Decision(
                allowed=False,
                policy_id="test.deny",
                reason=self.reason,
                hard_deny=True,
            )
        return Decision(allowed=True, policy_id="test.allow", reason="allowed")


def _client(engine: OperationEngine) -> PolicyClient:
    return PolicyClient(engine, mode="enforce", cache_ttl_s=0)


def _settings():
    return make_settings(vault_master_key_ref=KEY)


async def _seed_tenant(app) -> None:
    tenant = Tenant(
        id="tenant-1",
        owner_uid="u-1",
        display_name="tenant",
        namespace="tidal-u-u-1",
        quota=TenantQuota(),
        created_at=FixedClock().now(),
    )
    await app.state.repos.tenants.save(tenant)
    await app.state.repos.tenant_meta.set_status(tenant.id, "active")


async def test_pep1_task_submit_denied_before_creation() -> None:
    clock = FixedClock()
    settings = _settings()
    app = create_api_app(
        settings,
        memory_bundle(clock=clock.now),
        policy_client=_client(OperationEngine({Operations.TASK_SUBMIT})),
    )
    await _seed_tenant(app)
    headers = headers_for(settings, clock, "u-1", "tenant-1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as api:
        response = await api.post(
            "/api/v1/tasks", json=code_dev_payload(), headers=headers
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "policy_denied"
    tasks, total = await app.state.repos.tasks.list(None, None, 1, 10)
    assert total == 0 and tasks == []


def _runner_app(engine: OperationEngine):
    gateway = FakeK8sGateway()
    meta = MemoryRunMetadataRepo()
    audit = MemoryAuditRepo()
    pool = PooledNamespacePool(
        NamespacePool(
            KubernetesNamespaceProvisioner(gateway),
            config=NamespacePoolConfig(min_warm=0),
            clock=lambda: FixedClock().now(),
        )
    )
    launcher = KubernetesJobLauncher(
        gateway,
        meta,
        RunnerSettings(image=IMAGE).render_config(),
        SandboxPreflight(gateway),
        policy_client=_client(engine),
        namespace_pool=pool,
        audit_sink=audit,
    )
    services = RunnerServices(
        token_validator=TokenValidator(RUNNER_SECRET),
        job_control=JobControlService(launcher, meta),
        task_repo=MemoryTaskRepo(),
        ready_check=lambda: True,
        namespace_pool=pool,
    )
    return create_runner_app(services), gateway, pool, audit


def _tenant() -> Tenant:
    return Tenant(
        id="tenant-1",
        owner_uid="u-1",
        display_name="tenant",
        namespace="tidal-u-u-1",
        quota=TenantQuota(),
        created_at=FixedClock().now(),
    )


def _task(params: dict | None = None):
    return make_task(
        task_type=TaskType.CODE_DEV,
        params=params or {"prompt": "hi"},
        state=TaskState.ADMITTED,
    )


async def _launch(app, task, tenant) -> httpx.Response:
    token = TokenValidator(RUNNER_SECRET).issue(
        "service:scheduler", "platform", role="service", ttl_s=600
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        return await client.post(
            "/internal/v1/jobs",
            json={
                "task": task.model_dump(mode="json"),
                "tenant": tenant.model_dump(mode="json"),
            },
            headers={"Authorization": f"Bearer {token}"},
        )


async def test_pep2_placement_denied_before_any_manifest() -> None:
    engine = OperationEngine({Operations.TASK_SCHEDULE})
    app, gateway, pool, audit = _runner_app(engine)
    response = await _launch(app, _task(), _tenant())
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "policy_denied"
    assert gateway.applied == []
    assert (await pool.stats()).total == 0
    assert engine.operations == [Operations.TASK_SCHEDULE]
    entries, _total = await audit.query(None, 1, 10)
    denials = [entry for entry in entries if entry.action == "policy.denied"]
    assert denials and denials[-1].payload["operation"] == "task.schedule"
    assert denials[-1].payload["hard_deny"] is True


async def test_pep2_allow_launch_allocates_a_pooled_namespace() -> None:
    engine = OperationEngine(set())
    app, gateway, pool, _audit = _runner_app(engine)
    response = await _launch(app, _task(), _tenant())
    assert response.status_code == 201, response.text
    kinds = [obj["kind"] for _fm, obj in gateway.applied]
    assert kinds[0] == "Namespace"
    assert "ConfigMap" in kinds and "Job" in kinds
    stats = await pool.stats()
    assert stats.total == 1 and stats.in_use == 1


async def test_pep4_egress_denied_after_placement_before_manifest() -> None:
    engine = OperationEngine({Operations.EGRESS_CONNECT})
    app, gateway, pool, _audit = _runner_app(engine)
    response = await _launch(
        app,
        _task({"prompt": "hi", "egress_destinations": ["https://outside.example"]}),
        _tenant(),
    )
    assert response.status_code == 403, response.text
    assert gateway.applied == []
    assert (await pool.stats()).total == 0
    assert engine.operations == [Operations.TASK_SCHEDULE, Operations.EGRESS_CONNECT]


async def test_pep3_credential_use_denied_before_decryption_or_lease() -> None:
    clock = FixedClock()
    audit = MemoryAuditRepo()
    leases_repo = MemoryLeaseRepo()
    leases = LeaseService(
        leases_repo,
        audit=audit,
        clock=clock.now,
        task_window_lookup=lambda task_id: _window(task_id, clock),
    )
    vault = Vault(
        LocalKMS(base64.b64decode(KEY)),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock.now,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lambda task_id: _window(task_id, clock),
        policy_client=_client(OperationEngine({Operations.CREDENTIAL_USE})),
        leases=leases,
    )
    credential = await vault.register(
        "u-1",
        CredentialPurpose.GIT_PUSH,
        "git.example.com",
        {"repo": "org/repo", "branch": "main"},
        b"secret",
        3600,
    )
    with pytest.raises(ForbiddenError) as denied:
        async with vault.use(credential.id, task_id="task-1", owner_uid="u-1"):
            raise AssertionError("denied credential must never yield")
    assert denied.value.code == "policy_denied"
    assert await leases_repo.by_task("task-1") == []
    assert (await vault.list("u-1"))[0].status == "active"


async def _window(task_id: str, clock: FixedClock) -> TaskWindow:
    now = clock.now()
    return TaskWindow(task_id, "u-1", now - timedelta(hours=1), now + timedelta(hours=1))


def _subject_resolver(clearance: DataLevel):
    async def resolver(uid: str, now):  # noqa: ANN001, ANN202
        del now
        return PrincipalAttributes(
            uid=uid,
            roles=frozenset({"employee"}),
            clearance=clearance,
            status="active",
        )

    return resolver


def _vault_with_real_pdp(clock: FixedClock, clearance: DataLevel, audit, leases):
    return Vault(
        LocalKMS(base64.b64decode(KEY)),
        store=MemoryCredentialStore(),
        audit=audit,
        clock=clock.now,
        host_policy=HostPolicy(entries=("git.example.com",), require=True),
        task_window_lookup=lambda task_id: _window(task_id, clock),
        policy_client=PolicyClient(
            OpaStylePDP(), mode="enforce", cache_ttl_s=0
        ),
        leases=leases,
        subject_resolver=_subject_resolver(clearance),
    )


async def test_pep3_real_pdp_denies_low_clearance_before_decryption() -> None:
    clock = FixedClock()
    audit = MemoryAuditRepo()
    leases_repo = MemoryLeaseRepo()
    leases = LeaseService(
        leases_repo,
        audit=audit,
        clock=clock.now,
        task_window_lookup=lambda task_id: _window(task_id, clock),
        subject_resolver=_subject_resolver(DataLevel.L1),
    )
    vault = _vault_with_real_pdp(clock, DataLevel.L1, audit, leases)
    credential = await vault.register(
        "u-1",
        CredentialPurpose.GIT_PUSH,
        "git.example.com",
        {"repo": "org/repo", "branch": "main"},
        b"secret",
        3600,
    )
    with pytest.raises(ForbiddenError) as denied:
        async with vault.use(credential.id, task_id="task-1", owner_uid="u-1"):
            raise AssertionError("denied credential must never yield")
    assert denied.value.code == "policy_denied"
    assert await leases_repo.by_task("task-1") == []


async def test_pep3_real_pdp_allows_sufficient_clearance() -> None:
    clock = FixedClock()
    audit = MemoryAuditRepo()
    leases_repo = MemoryLeaseRepo()
    leases = LeaseService(
        leases_repo,
        audit=audit,
        clock=clock.now,
        task_window_lookup=lambda task_id: _window(task_id, clock),
        subject_resolver=_subject_resolver(DataLevel.L3),
    )
    vault = _vault_with_real_pdp(clock, DataLevel.L3, audit, leases)
    credential = await vault.register(
        "u-1",
        CredentialPurpose.GIT_PUSH,
        "git.example.com",
        {"repo": "org/repo", "branch": "main"},
        b"secret",
        3600,
    )
    async with vault.use(credential.id, task_id="task-1", owner_uid="u-1") as secret:
        assert bytes(secret) == b"secret"
    assert len(await leases_repo.by_task("task-1")) == 1