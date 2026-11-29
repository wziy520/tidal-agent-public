"""MCP gateway settings (``TIDAL_MCP_*``)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class McpGatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_MCP_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    max_request_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    require_allowlist: bool = True
    host_allowlist: str = ""
    internal_cidr_allowlist: str = ""
    allow_http: bool = False
    allowed_ports: str = "443,80"
    connect_timeout_s: float = Field(default=5.0, gt=0)
    timeout_s: float = Field(default=30.0, gt=0)
    tool_timeout_s: float = Field(default=60.0, gt=0)
    max_result_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    max_result_chars: int = Field(default=200_000, ge=1000)
    max_schema_bytes: int = Field(default=65_536, ge=1024)
    max_description_bytes: int = Field(default=8192, ge=128)
    ratelimit_rps: float = Field(default=20.0, gt=0)
    ratelimit_burst: int = Field(default=40, ge=1)
    server_ratelimit_rps: float = Field(default=100.0, gt=0)
    server_ratelimit_burst: int = Field(default=200, ge=1)
    discovery_rps: float = Field(default=5.0, gt=0)
    discovery_burst: int = Field(default=10, ge=1)
    ratelimit_fail_open: bool = True
    rediscover_s: int = Field(default=300, ge=0)
    schema_pin_enforce: bool = True
    auto_approve_discovery: bool = False
    enable_l3: bool = False
    approval_token_ttl_s: int = Field(default=300, ge=1, le=300)
    credential_backend: str = "pg_encrypted"
    cred_key: str = Field(default="", repr=False)
    cred_ttl_s: int = Field(default=600, ge=1, le=900)
    cred_max_ttl_s: int = Field(default=900, ge=1, le=900)
    audit_fail_mode: str = "closed"
    legacy_session: bool = False
    jwt_aud: str = "mcp-gateway"
    dev_auth_secret: str = Field(default="", repr=False)
    oidc_jwks_url: str = ""
    platform_aud: str = "https://mcp.tidal.example.com"
    platform_qps: float = Field(default=10.0, gt=0)
    platform_burst: int = Field(default=20, ge=1)
    platform_submit_per_min: int = Field(default=20, ge=1)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)
    # Route outbound MCP traffic through the egress gateway (empty = direct).
    egress_proxy_url: str = ""

    @property
    def host_allowlist_entries(self) -> tuple[str, ...]:
        return _split(self.host_allowlist)

    @property
    def internal_cidrs(self) -> tuple[str, ...]:
        return _split(self.internal_cidr_allowlist)

    @property
    def allowed_port_numbers(self) -> tuple[int, ...]:
        ports = []
        for chunk in _split(self.allowed_ports):
            try:
                ports.append(int(chunk))
            except ValueError:
                continue
        return tuple(ports) or (443,)


def _split(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())