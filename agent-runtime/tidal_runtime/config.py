"""Runtime settings (``TIDAL_*``); every external pointer is injectable."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class RuntimeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    task_spec_path: str = "/etc/tidal/task.json"
    token_path: str = "/var/run/secrets/tidal/token"
    drain_sentinel_path: str = "/var/run/tidal/drain"
    workspace: str = "/workspace"
    # Spec 13 §7: the sandbox runtime hosts the 135 executable workflows.  Set
    # ``workflow_enabled=false`` only for a legacy-only deployment; an explicit
    # root lets a mounted catalogue replace the packaged definitions.
    workflow_enabled: bool = True
    workflow_root: str = ""
    model_gateway_url: str = "http://model-gateway.tidal-system:8443"
    mcp_gateway_url: str = "http://mcp-gateway.tidal-system:8443"
    artifact_endpoint: str = "http://tidal-runner.tidal-system:8002"
    #: Sandbox audit: forward step/command evidence through the runner's
    #: task-token authenticated internal API.  Shares ``artifact_endpoint``
    #: unless an explicit endpoint is configured.
    audit_enabled: bool = True
    audit_endpoint: str = ""
    artifact_bucket: str = "tidal-artifacts"
    checkpoint_root: str = ""
    heartbeat_interval_s: int = Field(default=30, gt=0)
    active_deadline_s: int = Field(default=3600, gt=0)
    watchdog_lead_s: int = Field(default=30, ge=0)
    watchdog_interval_s: int = Field(default=5, gt=0)
    handler_version: str = "1.0.0"
    max_artifact_bytes: int = Field(default=200 * 1024 * 1024, gt=0)
    max_total_bytes: int = Field(default=20 * 1024**3, gt=0)
    http_timeout_s: float = Field(default=300.0, gt=0)
    health_port: int = Field(default=8080, ge=0, lt=65536)

    def checkpoint_root_uri(self, tenant_id: str, task_id: str) -> str:
        if self.checkpoint_root:
            return self.checkpoint_root.rstrip("/") + "/"
        return f"s3://{self.artifact_bucket}/{tenant_id}/{task_id}/"


def read_task_token(path: str) -> str | None:
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None