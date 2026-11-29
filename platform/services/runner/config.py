"""Runner settings (``TIDAL_RUNNER_*``) and RenderConfig assembly."""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from services.runner.renders.context import RenderConfig
from tidal.errors import ValidationError


class RunnerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_RUNNER_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    image: str = ""
    mode: Literal["production", "memory"] = "production"
    require_pg: bool = True
    namespace_prefix: str = "tidal-u-"
    drain_grace_s: int = Field(default=120, gt=0)
    job_ttl_s: int = Field(default=3600, gt=0)
    retry_base_s: int = Field(default=30, gt=0)
    retry_cap_s: int = Field(default=600, gt=0)
    max_attempts: int = Field(default=3, gt=0)
    max_preemptions: int = Field(default=10, gt=0)
    heartbeat_interval_s: int = Field(default=30, gt=0)
    heartbeat_ttl_s: int = Field(default=90, gt=0)
    stale_after_s: int = Field(default=90, gt=0)
    presign_ttl_s: int = Field(default=900, gt=0)
    artifact_max_bytes: int = Field(default=200 * 1024 * 1024, gt=0)
    gvisor_node_label: str = "tidal.io/sandbox"
    agent_node_label: str = "tidal.io/agent-allowed"
    sandbox_cpu_margin: float = Field(default=0.15, ge=0.0, lt=1.0)
    kueue_enabled: bool = True
    model_gateway_url: str = "http://model-gateway.tidal-system:8443"
    mcp_gateway_url: str = "http://mcp-gateway.tidal-system:8443"
    artifact_endpoint: str = "http://tidal-runner.tidal-system:8002"
    artifact_bucket: str = "tidal-artifacts"
    object_store_tenant_prefix: str = "tenants"
    egress_proxy_url: str = "http://egress-gateway.tidal-system:8443"
    egress_no_proxy: str = (
        "localhost,127.0.0.1,.svc,.corp.internal,"
        "model-gateway.tidal-system,mcp-gateway.tidal-system,"
        "tidal-runner.tidal-system"
    )
    harbor_registry: str = "registry.internal/tidal"
    image_pull_secrets: str = "tidal-registry"
    workspace_size_gi: int = Field(default=20, gt=0)
    tmp_size_gi: int = Field(default=1, gt=0)
    ephemeral_storage_gi: int = Field(default=10, gt=0)
    token_audience: str = "tidal-platform"
    token_ttl_s: int = Field(default=3600, gt=0)
    dev_auth_secret: str = Field(default="", repr=False)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)
    # Spec 13 §7: workflow tasks execute in the sandboxed Job; the runner needs
    # the validated catalogue for routing + gVisor trust classification.  An
    # explicit root replaces the packaged/mounted definitions.
    workflow_root: str = ""
    port: int = Field(default=8002, gt=0, lt=65536)
    k8s_in_cluster: bool = True
    k8s_kubeconfig: str = ""

    def render_config(self) -> RenderConfig:
        if not self.image or "@sha256:" not in self.image:
            raise ValidationError(
                "runner image must be pinned by digest (image@sha256:...)"
            )
        return RenderConfig(
            image=self.image,
            model_gateway_url=self.model_gateway_url,
            mcp_gateway_url=self.mcp_gateway_url,
            artifact_endpoint=self.artifact_endpoint,
            artifact_bucket=self.artifact_bucket,
            object_store_tenant_prefix=self.object_store_tenant_prefix,
            egress_proxy_url=self.egress_proxy_url,
            egress_no_proxy=self.egress_no_proxy,
            harbor_registry=self.harbor_registry,
            image_pull_secrets=tuple(
                name.strip()
                for name in self.image_pull_secrets.split(",")
                if name.strip()
            ),
            sandbox_node_label=self.gvisor_node_label,
            agent_node_label=self.agent_node_label,
            kueue_enabled=self.kueue_enabled,
            job_ttl_s=self.job_ttl_s,
            drain_grace_s=self.drain_grace_s,
            workspace_size_gi=self.workspace_size_gi,
            tmp_size_gi=self.tmp_size_gi,
            ephemeral_storage_gi=self.ephemeral_storage_gi,
            token_audience=self.token_audience,
            token_ttl_s=self.token_ttl_s,
            heartbeat_interval_s=self.heartbeat_interval_s,
        )