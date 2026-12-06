"""Platform settings (contract section 8), env prefix ``TIDAL_``.

Settings are frozen and fail fast on invalid combinations.  Secrets are marked
``repr=False`` so they never leak into logs or error dumps.
"""

from __future__ import annotations

from datetime import time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tidal.errors import ValidationError

_DEFAULT_PG_DSN = "postgresql+asyncpg://tidal:tidal@localhost:5432/tidal"
_DEFAULT_REDIS_URL = "redis://localhost:6379/0"


class TidalSettings(BaseSettings):
    """All platform tunables; override with ``TIDAL_<FIELD_NAME>``."""

    model_config = SettingsConfigDict(
        env_prefix="TIDAL_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    # --- contract section 8 -------------------------------------------------
    schedule_interval_s: int = Field(default=5, gt=0)
    batch_max: int = Field(default=500, gt=0)
    watchdog_interval_s: int = Field(default=30, gt=0)
    # D-019: relaxed inference SLO thresholds (Q-004).
    theta_start: float = Field(default=0.25, gt=0.0, le=1.0)
    theta_stop: float = Field(default=0.15, ge=0.0, le=1.0)
    tp8_theta_start: float = Field(default=0.35, gt=0.0, le=1.0)
    tp8_theta_stop: float = Field(default=0.25, ge=0.0, le=1.0)
    stop_streak: int = Field(default=2, ge=1)
    start_streak: int = Field(default=3, ge=1)
    drain_lead_min: int = Field(default=15, ge=0)
    density_cap_per_node: int = Field(default=96, gt=0)  # D-018
    tz: str = "Asia/Shanghai"
    # D-014: weekday window 18:00-08:00 plus load-triggered opening.
    weekday_window: str = "18:00-08:00"
    watermark_trigger: bool = True
    watermark_low: float = Field(default=0.30, gt=0.0, lt=1.0)
    watermark_streak: int = Field(default=4, ge=1)
    watermark_close_streak: int = Field(default=2, ge=1)
    job_ttl_s: int = Field(default=3600, gt=0)
    max_attempts: int = Field(default=3, gt=0)
    # D-018 node specification (Q-002).
    node_cpu: int = Field(default=256, gt=0)
    node_mem_gb: int = Field(default=2048, gt=0)
    node_ssd_gb: int = Field(default=16384, gt=0)
    pg_dsn: str = Field(default=_DEFAULT_PG_DSN, repr=False)
    redis_url: str = Field(default=_DEFAULT_REDIS_URL, repr=False)
    s3_endpoint: str = "http://localhost:9000"
    s3_bucket: str = "tidal-artifacts"
    s3_access_key: str = Field(default="", repr=False)
    s3_secret_key: str = Field(default="", repr=False)
    s3_region: str = "us-east-1"
    model_gateway_url: str = "http://localhost:8004"
    mcp_gateway_url: str = "http://localhost:8005"
    oidc_issuer: str = "http://localhost:8000/oidc"
    # D-015 / Q-005: OAuth2 self-hosted IdP (apiserver consumes these).
    oauth2_issuer: str = "http://localhost:8000/oauth2"
    oauth2_client_id: str = "tidal-console"
    oauth2_introspection_url: str = "http://localhost:8000/oauth2/introspect"
    oauth2_userinfo_url: str = "http://localhost:8000/oauth2/userinfo"
    # Q-009: Harbor registry and tenant-scoped object/file storage.
    harbor_registry: str = "registry.internal/tidal"
    image_pull_secrets: str = "tidal-registry"
    object_store_tenant_prefix: str = "tenants"
    file_store_endpoint: str = "http://localhost:9000"
    dev_auth_secret: str = Field(default="", repr=False)

    # --- scheduler / watchdog extensions (spec 01 section 3.7) --------------
    admission_beta: float = Field(default=0.5, ge=0.0, le=1.0)
    ramp_up_s: int = Field(default=600, ge=0)
    ref_cpu_per_agent: float = Field(default=2.0, gt=0.0)
    agent_node_count: int = Field(default=1250, ge=0)
    agent_cpu_budget: float = Field(default=125000.0, ge=0.0)
    night_cpu_quota: int = Field(default=20000, ge=0)
    inference_lending_limit: int = Field(default=60000, ge=0)
    min_state_s: int = Field(default=600, ge=0)
    prometheus_url: str = "http://prometheus:9090"
    prom_query_timeout_s: float = Field(default=3.0, gt=0.0)
    stale_after_s: int = Field(default=90, gt=0)
    aging_alpha: float = Field(default=0.2, ge=0.0, le=1.0)
    aging_t_ref_s: float = Field(default=3600.0, gt=0.0)
    claim_lease_s: int = Field(default=30, gt=0)
    leader_key: str = "tidal:scheduler:leader"
    leader_ttl_s: int = Field(default=15, gt=0)
    manual_override_ttl_min: int = Field(default=240, gt=0)
    preempt_batch_max: int = Field(default=100, gt=0)
    emergency_streak: int = Field(default=2, ge=1)

    # --- capacity source / TP8 pool (spec 01 §1.9, §2.4) -------------------
    capacity_source: Literal["config", "kubernetes"] = "config"
    capacity_tp8_node_count: int = Field(default=0, ge=0)
    tp8_gate_enabled: bool = False
    # ClusterQueue reconciliation requires a live Kueue API.  Local compose
    # stacks have no cluster, so dev turns this off instead of logging a
    # traceback every scheduling tick.
    kueue_enabled: bool = True

    # --- E1 organisation / policy / namespace pool (spec 10 §2.3) ----------
    # Production default is enforce (review iteration 2, Top6 #1).  ``shadow``
    # remains an explicit opt-in canary mode; ``off`` is developer-only.
    policy_mode: Literal["off", "shadow", "enforce"] = "enforce"
    policy_bundle_url: str = ""
    policy_cache_ttl_s: int = Field(default=30, gt=0)
    # Fail-closed is the only supported failure mode (never degrade to allow).
    policy_fail_mode: Literal["closed"] = "closed"
    policy_bundle_max_age_s: int = Field(default=86_400, gt=0)
    policy_require_signature: bool = True
    namespace_pool_min: int = Field(default=20, ge=0)
    namespace_pool_max: int = Field(default=5000, gt=0)

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> TidalSettings:
        if not (0.0 <= self.theta_stop < self.theta_start <= 1.0):
            raise ValueError("require 0 <= theta_stop < theta_start <= 1")
        if not (0.0 <= self.tp8_theta_stop < self.tp8_theta_start <= 1.0):
            raise ValueError("require 0 <= tp8_theta_stop < tp8_theta_start <= 1")
        if self.namespace_pool_min > self.namespace_pool_max:
            raise ValueError("namespace_pool_min must not exceed namespace_pool_max")
        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"invalid timezone: {self.tz}") from exc
        try:
            self.parse_weekday_window()
        except ValidationError as exc:
            # P3-5: pydantic only wraps ValueError, not the domain error type.
            raise ValueError(exc.message or str(exc)) from exc
        return self

    @property
    def drain_lead(self) -> timedelta:
        return timedelta(minutes=self.drain_lead_min)

    def parse_weekday_window(self) -> list[tuple[time, time]]:
        """Parse ``"18:00-08:00[,hh:mm-hh:mm]"`` into time pairs."""

        raw = self.weekday_window.strip()
        if not raw:
            return []
        windows: list[tuple[time, time]] = []
        for chunk in raw.split(","):
            part = chunk.strip()
            if part.count("-") != 1:
                raise ValidationError(f"invalid weekday window segment: {part!r}")
            start_raw, end_raw = (p.strip() for p in part.split("-"))
            try:
                start = time.fromisoformat(start_raw)
                end = time.fromisoformat(end_raw)
            except ValueError as exc:
                raise ValidationError(f"invalid weekday window segment: {part!r}") from exc
            if start == end:
                raise ValidationError(f"window start equals end: {part!r}")
            windows.append((start, end))
        return windows


# Spec 01 uses ``Settings`` in type hints; keep both names pointing at one class.
Settings = TidalSettings