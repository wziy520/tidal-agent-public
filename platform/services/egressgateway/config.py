"""Egress gateway settings (``TIDAL_EGRESS_*`` and ``TIDAL_SOVEREIGNTY_*``)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from services.egressgateway.audit import AuditSink, MemoryEgressAuditSink
from tidal.sovereignty import SovereigntyError, SovereigntyProfile, default_profile


def _csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


class EgressGatewaySettings(BaseSettings):
    """Frozen, environment-driven policy for the single egress chokepoint."""

    model_config = SettingsConfigDict(
        env_prefix="TIDAL_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    sovereignty_profile: Literal["airgap_a", "airgap_b", "airgap_c"] = "airgap_b"
    egress_gateway_addr: str = "egress-gateway.tidal-system:8443"
    egress_fqdn_allowlist: str = ".corp.internal"
    egress_sni_allowlist: str = ".corp.internal"
    egress_allowed_methods: str = "GET,HEAD,POST,PUT,PATCH,DELETE,CONNECT"
    egress_allowed_ports: str = "443,8443,9000"
    egress_allowed_path_prefixes: str = "/"
    egress_deny_doh_dot: bool = True
    egress_deny_direct_ip: bool = True
    egress_deny_private_targets: bool = True
    egress_dlp_enabled: bool = True
    egress_max_request_bytes: int = Field(default=1_048_576, gt=0)
    egress_max_response_bytes: int = Field(default=10_485_760, gt=0)
    egress_check_max_body_bytes: int = Field(default=1_048_576, gt=0)
    egress_resolve_attempts: int = Field(default=2, ge=2, le=4)
    # Deployed model-endpoint suffixes (TIDAL_SOVEREIGNTY_MODEL_ENDPOINT_SUFFIXES)
    # feed the airgap/internal classification; empty keeps the built-in default.
    sovereignty_model_endpoint_suffixes: str = ""
    # Identity hardening: when a secret is configured, CONNECT/HTTP clients
    # must present a platform task JWT in ``Proxy-Authorization: Bearer``;
    # spoofable X-Tidal-* headers are then ignored.  Set require=true in
    # production so a missing secret aborts startup instead of trusting them.
    egress_identity_secret: str = Field(default="", repr=False)
    egress_identity_audience: str = "egress-gateway"
    egress_require_identity_token: bool = False
    # Service token for the internal decision API (empty = dev mode).
    egress_service_token: str = Field(default="", repr=False)
    egress_audit_required: bool = True
    egress_internet_proxy_enabled: bool = False
    # The forwarding proxy and the fail-closed startup check are ON by default;
    # a deployment that cannot satisfy the check refuses to start.
    egress_startup_check: bool = True
    egress_proxy_enabled: bool = True
    egress_proxy_listen: str = "0.0.0.0:8443"
    egress_audit_path: str = ""
    egress_tunnel_idle_timeout_s: float = Field(default=60.0, gt=0)

    @field_validator("egress_gateway_addr")
    @classmethod
    def _addr_non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("egress_gateway_addr must not be empty")
        return value.strip()

    @field_validator("egress_fqdn_allowlist", "egress_sni_allowlist")
    @classmethod
    def _allowlist_non_empty(cls, value: str) -> str:
        if not _csv(value):
            raise ValueError("allowlist must not be empty")
        return value

    def fqdn_patterns(self) -> tuple[str, ...]:
        return _csv(self.egress_fqdn_allowlist)

    def sni_patterns(self) -> tuple[str, ...]:
        return _csv(self.egress_sni_allowlist)

    def allowed_methods(self) -> frozenset[str]:
        return frozenset(item.upper() for item in _csv(self.egress_allowed_methods))

    def allowed_ports(self) -> frozenset[int]:
        ports: set[int] = set()
        for item in _csv(self.egress_allowed_ports):
            port = int(item)
            if not 1 <= port <= 65535:
                raise ValueError(f"invalid egress port: {port}")
            ports.add(port)
        if not ports:
            raise ValueError("at least one egress port is required")
        return frozenset(ports)

    def allowed_path_prefixes(self) -> tuple[str, ...]:
        prefixes = _csv(self.egress_allowed_path_prefixes)
        return prefixes or ("/",)

    def armed_profile(self) -> SovereigntyProfile:
        suffixes = _csv(self.sovereignty_model_endpoint_suffixes)
        if suffixes:
            return default_profile(self.sovereignty_profile, suffixes=suffixes)
        return default_profile(self.sovereignty_profile)

    def require_audit_sink(self, sink: AuditSink | None) -> AuditSink:
        """Audit is mandatory: a missing sink is a configuration failure."""

        if sink is not None:
            return sink
        if self.egress_audit_required:
            raise SovereigntyError("egress audit sink is required (fail-closed)")
        return MemoryEgressAuditSink()