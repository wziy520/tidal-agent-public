"""Distributor settings (``TIDAL_DISTRIBUTOR_*``, ``TIDAL_VAULT_*``)."""

from __future__ import annotations

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DistributorSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_DISTRIBUTOR_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    service_token: str = Field(default="", repr=False)
    # Downstream service-JWT validation (preferred over a static token).
    service_jwt_secret: str = Field(default="", repr=False)
    service_jwt_audience: str = "tidal-platform"
    service_jwt_issuer: str = ""
    git_base_url: str = "https://git.internal"
    # D10: when set, use real local bare repositories (git CLI) instead of the
    # JSON HTTP git host.  Air-gapped deployments mount a repository root.
    git_local_root: str = ""
    git_host_allowlist: list[str] = Field(default_factory=list)
    webhook_allowlist: list[str] = Field(default_factory=list)
    allow_http: bool = False
    distribution_grace_s: int = Field(default=3600, gt=0)
    # Legacy single-target limit (env: TIDAL_DISTRIBUTOR_SINGLE_MAX_TARGETS).
    single_max_targets: int = Field(default=10, gt=0, le=50)
    # Multi-repo plans (spec 10 E4): env TIDAL_DISTRIBUTOR_MAX_TARGETS.
    max_plan_targets: int = Field(
        default=500,
        ge=1,
        le=500,
        validation_alias=AliasChoices(
            "TIDAL_DISTRIBUTOR_MAX_TARGETS", "max_plan_targets"
        ),
    )
    preview_ttl_s: int = Field(default=3600, gt=0)
    rate_limit_per_host: int = Field(default=10, ge=1, le=100)
    git_timeout_s: float = Field(default=30.0, gt=0.0)
    webhook_timeout_s: float = Field(default=10.0, gt=0.0)
    vault_master_key_ref: str = Field(default="", repr=False)
    # Production must persist distribution/preview state; point this at a
    # mounted volume (default is the container data directory).
    state_dir: str = "/var/lib/tidal/distributor"
    # A random in-process vault key invalidates every credential on restart;
    # opt in explicitly for throw-away dev stacks only.
    allow_ephemeral_vault_key: bool = False
    file_sync_url_scheme: str = "https"
    jit_token_endpoint: str = ""
    jit_client_id: str = ""
    jit_client_secret: str = Field(default="", repr=False)
    jit_revocation_endpoint: str = ""
    gitlab_base_url: str = ""
    # Route git-host calls through the egress gateway (empty = direct).
    egress_proxy_url: str = ""
    # E7a fairness: per-owner rolling-window rate and weighted round-robin.
    owner_rate_per_min: int = Field(default=60, ge=1)
    fair_window_s: float = Field(default=60.0, gt=0.0)
    fair_max_batch: int = Field(default=200, ge=1)
    owner_weights: dict[str, float] = Field(default_factory=dict)

    @property
    def max_targets(self) -> int:
        """Backwards-compatible name for the legacy single-target limit."""

        return self.single_max_targets

    @model_validator(mode="after")
    def _require_allowlists(self) -> DistributorSettings:
        hosts = (self.git_base_url, self.gitlab_base_url)
        if not self.allow_http and any(url.startswith("http://") for url in hosts):
            raise ValueError("http git hosts require allow_http=true")
        return self