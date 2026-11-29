"""API server settings (``TIDAL_`` environment prefix).

Extends the shared :class:`tidal.config.TidalSettings` with the access-layer
tunables defined by Spec 04 section 3.3.  Settings are frozen; every threshold
is configuration-driven (no magic numbers in routers or services).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from tidal.config import TidalSettings

DEFAULT_ROLE_MAP: dict[str, str] = {
    "tidal-platform-admin": "platform-admin",
    "tidal-tenant-admin": "tenant-admin",
    "tidal-auditor": "auditor",
}


class APISettings(TidalSettings):
    """Frozen access-layer configuration."""

    api_prefix: str = "/api/v1"
    dev_auth: bool = False
    jwt_ttl_s: int = Field(default=28800, gt=0)
    refresh_ttl_s: int = Field(default=2_592_000, gt=0)
    jwt_issuer: str = "tidal-apiserver"
    jwt_audience: str = "tidal"
    mcp_audience: str = "https://mcp.tidal.example.com"
    session_cookie_name: str = "tidal_session"
    cookie_secure: bool = False

    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    oidc_redirect_uri: str = "http://localhost:8000/api/v1/auth/callback"
    oidc_authorization_endpoint: str = ""
    oidc_token_endpoint: str = ""
    oidc_jwks_uri: str = ""
    oidc_role_claim: str = "groups"
    oidc_role_map: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_ROLE_MAP))
    oidc_http_timeout_s: float = Field(default=5.0, gt=0.0)
    oidc_state_ttl_s: int = Field(default=600, gt=0)
    oidc_jwks_ttl_s: int = Field(default=3600, gt=0)
    oidc_login_redirect_default: str = "/console"

    # --- OAuth2 self-hosted IdP (D-015, Q-005) -----------------------------
    oauth2_issuer: str = ""
    oauth2_client_id: str = ""
    oauth2_client_secret: str = Field(default="", repr=False)
    oauth2_authorization_url: str = ""
    oauth2_token_url: str = ""
    oauth2_userinfo_url: str = ""
    oauth2_introspection_url: str = ""
    oauth2_redirect_uri: str = (
        "http://localhost:8000/api/v1/auth/oauth2/callback"
    )
    oauth2_scope: str = "openid profile email"
    oauth2_role_claim: str = "groups"
    oauth2_role_map: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_ROLE_MAP))
    oauth2_http_timeout_s: float = Field(default=5.0, gt=0.0)
    oauth2_state_ttl_s: int = Field(default=600, gt=0)
    oauth2_service_clients: dict[str, str] = Field(
        default_factory=dict, repr=False
    )
    oauth2_service_tenant: str = "platform"
    oauth2_service_role: Literal[
        "employee", "tenant-admin", "platform-admin", "auditor"
    ] = "platform-admin"
    oauth2_service_token_ttl_s: int = Field(default=3600, gt=0)
    oauth2_service_token_rate_per_min: int = Field(default=60, gt=0)

    submit_rate_per_min: int = Field(default=10, gt=0)
    max_queue_depth_per_tenant: int = Field(default=1000, gt=0)
    # D5: SCIM 2.0 ingress (enterprise IdP) pagination and per-client limit.
    scim_page_max: int = Field(default=200, ge=1, le=1000)
    scim_rate_limit_rpm: int = Field(default=600, ge=1)
    max_task_cpu: float = Field(default=8.0, gt=0.0)
    max_task_mem_gb: float = Field(default=32.0, gt=0.0)
    soft_priority_penalty: int = Field(default=10, ge=0)
    rate_limit_window_s: int = Field(default=70, gt=0)

    cost_cpu_hour: float = Field(default=0.0, ge=0.0)
    cost_per_1k_tokens: float = Field(default=0.0, ge=0.0)
    # None falls back to ``cost_per_1k_tokens`` (single-price deployments).
    cost_per_1k_completion_tokens: float | None = Field(default=None, ge=0.0)
    usage_default_days: int = Field(default=30, ge=1)
    usage_max_days: int = Field(default=366, ge=1)

    # --- real chargeback settlements (D-016, Q-014) ------------------------
    settlement_currency: str = "CNY"
    settlement_page_max: int = Field(default=200, gt=0)

    # --- credentials vault / distribution (N-001, D-017) -------------------
    credential_allowed_hosts: list[str] = Field(default_factory=list)
    credential_owner_hosts: dict[str, list[str]] = Field(default_factory=dict)
    credential_require_allowlist: bool = True
    credential_default_ttl_s: int = Field(default=2_592_000, gt=0)
    credential_max_ttl_s: int = Field(default=7_776_000, gt=0)
    credential_max_secret_bytes: int = Field(default=65_536, gt=0)
    vault_master_key_ref: str = Field(default="", repr=False)
    vault_platform_admins: list[str] = Field(default_factory=list)
    distribution_max_targets: int = Field(default=10, gt=0)
    distribution_max_retries: int = Field(default=3, ge=0)
    distribution_grace_s: int = Field(default=3600, ge=0)
    # P0: production delivery runs in the distributor Deployment.  An empty URL
    # keeps the in-process/dev behaviour (no remote delivery).
    distributor_url: str = ""
    distributor_service_token: str = Field(default="", repr=False)

    # --- review workbench + value metrics (Spec 15, product decision Q15) --
    # Hours saved per delivered task, before user feedback calibration.
    value_hours_by_task_type: dict[str, float] = Field(
        default_factory=lambda: {
            "code_dev": 1.0,
            "code_eval": 1.0,
            "review": 0.5,
            "doc": 0.3,
            "data": 0.3,
        }
    )
    value_hours_default: float = Field(default=0.5, ge=0.0)
    review_queue_page_max: int = Field(default=200, gt=0)

    # --- notifications by uid (Q-013) --------------------------------------
    notification_default_channels: list[str] = Field(
        default_factory=lambda: ["inapp"]
    )
    notification_default_events: list[str] = Field(
        default_factory=lambda: [
            "task.succeeded",
            "task.failed",
            "task.cancelled",
        ]
    )

    audit_page_max: int = Field(default=200, gt=0)
    cors_origins: list[str] = Field(default_factory=list)
    status_cache_key: str = "tidal:status:latest"
    task_log_cache_prefix: str = "task:logs:"
    task_artifact_cache_prefix: str = "task:artifacts:"
    artifact_presign_ttl_s: int = Field(default=900, gt=0, le=604_800)
    upload_max_bytes: int = Field(default=104_857_600, gt=0)
    upload_memory_max_bytes: int = Field(default=16_777_216, gt=0)

    mcp_tool_timeout_s: float = Field(default=2.0, gt=0.0)
    mcp_rate_limit_rps: int = Field(default=10, gt=0)
    mcp_submit_per_min: int = Field(default=20, gt=0)
    mcp_session_submit_cap: int = Field(default=100, gt=0)
    mcp_next_poll_fast_ms: int = Field(default=2000, gt=0)
    mcp_next_poll_slow_ms: int = Field(default=30000, gt=0)

    # --- personal access tokens and user MCP configuration (E6b) -----------
    pat_default_ttl_days: int = Field(default=90, gt=0)
    pat_max_ttl_days: int = Field(default=365, ge=1)
    pat_max_per_user: int = Field(default=20, gt=0)
    mcp_config_max_per_user: int = Field(default=100, gt=0)
    mcp_config_max_tools: int = Field(default=50, gt=0)

    ready_timeout_s: float = Field(default=1.0, gt=0.0)
    seed_templates: bool = True
    # Spec 13 §7: the API server publishes and validates the 135 workflow
    # definitions.  An explicit directory (``TIDAL_WORKFLOW_DIR``) replaces
    # the packaged/mounted repository defaults; production images mount or
    # copy the bundle at ``/app/workflows``.
    workflow_dir: str = ""

    @model_validator(mode="after")
    def _validate_dev_auth(self) -> APISettings:
        if self.dev_auth and not self.dev_auth_secret:
            raise ValueError("dev_auth requires dev_auth_secret")
        return self