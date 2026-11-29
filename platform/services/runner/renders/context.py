"""Render inputs for runner manifests (spec 02 section 2.2).

Rendering is a pure function of these frozen inputs: no clock, environment or
Kubernetes client is consulted.  Tests can therefore pin ``now`` and diff the
output deterministically.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from tidal.models import Task, Tenant

TASK_SPEC_DIR = "/etc/tidal"
TASK_SPEC_PATH = "/etc/tidal/task.json"
TOKEN_MOUNT_DIR = "/var/run/secrets/tidal"
TOKEN_FILE = "token"
APP_LABEL = "tidal-agent"
MANAGED_BY = "tidal"
WORKSPACE_MOUNT = "/workspace"
TMP_MOUNT = "/tmp"


class TrustLevel(str, Enum):  # noqa: UP042 - explicit str enum keeps k8s labels plain
    UNTRUSTED = "untrusted"
    TRUSTED_READONLY = "trusted_readonly"


@dataclass(frozen=True)
class RenderConfig:
    """Static deployment values injected into every render call."""

    image: str
    model_gateway_url: str = "http://model-gateway.tidal-system:8443"
    mcp_gateway_url: str = "http://mcp-gateway.tidal-system:8443"
    artifact_endpoint: str = "http://tidal-runner.tidal-system:8002"
    artifact_bucket: str = "tidal-artifacts"
    object_store_tenant_prefix: str = "tenants"
    harbor_registry: str = "registry.internal/tidal"
    image_pull_secrets: tuple[str, ...] = ("tidal-registry",)
    agent_node_label: str = "tidal.io/agent-allowed"
    sandbox_node_label: str = "tidal.io/sandbox"
    runtime_class: str = "gvisor"
    priority_class: str = "tidal-agent"
    service_account: str = "tidal-agent"
    job_ttl_s: int = 3600
    drain_grace_s: int = 120
    token_audience: str = "tidal-platform"
    token_ttl_s: int = 3600
    kueue_enabled: bool = True
    render_timestamp: bool = False
    workspace_size_gi: int = 20
    tmp_size_gi: int = 1
    ephemeral_storage_gi: int = 10
    heartbeat_interval_s: int = 30
    model_alias: str = "deepseek-v4.1-flash-1017"
    allowed_mcp_tools: tuple[str, ...] = ()
    # The egress gateway is the only exit path; Jobs receive it as a proxy.
    # Empty disables injection (development or gateways handled by the mesh).
    egress_proxy_url: str = ""
    egress_no_proxy: str = (
        "localhost,127.0.0.1,.svc,.corp.internal,"
        "model-gateway.tidal-system,mcp-gateway.tidal-system,"
        "tidal-runner.tidal-system"
    )


@dataclass(frozen=True)
class RenderInput:
    """Everything a manifest renderer may look at."""

    task: Task
    tenant: Tenant
    config: RenderConfig
    job_name: str
    now: datetime
    trust_level: TrustLevel | str
    checkpoint_prefix: str

    @property
    def trust(self) -> TrustLevel:
        try:
            return TrustLevel(self.trust_level)
        except ValueError as exc:
            raise ValueError(f"invalid trust_level: {self.trust_level!r}") from exc

    @property
    def namespace(self) -> str:
        return self.tenant.namespace

    @property
    def task_id(self) -> str:
        return self.task.id