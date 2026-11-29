"""Fail-closed startup self-check for the egress gateway (Spec 10 §3.2.3).

The gateway is the single egress chokepoint.  It must refuse to start when its
configuration would create an external path: public FQDN entries in an airgap
B profile, an internet proxy in A/B, disabled deny flags, an invalid gateway
address, or an external DNS resolver that answers the negative probe.  The
check runs by default (``TIDAL_EGRESS_STARTUP_CHECK=true``) inside the FastAPI
lifespan, so a misconfigured process exits instead of becoming ready.
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.fqdn import (
    DestinationError,
    DnsResolver,
    SystemResolver,
    normalize_host,
    pattern_matches,
)
from tidal.sovereignty import SovereigntyError, SovereigntySettings

__all__ = [
    "StartupReport",
    "enforce_startup",
    "parse_listen",
    "run_startup_checks",
]

READ_ONLY_METHODS = frozenset({"GET", "HEAD", "CONNECT"})
REQUIRED_DENY_FLAGS = (
    "egress_deny_doh_dot",
    "egress_deny_direct_ip",
    "egress_deny_private_targets",
    "egress_audit_required",
)


class StartupReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    failures: tuple[str, ...] = ()
    resolved_external: tuple[str, ...] = ()
    negative_dns_hosts: tuple[str, ...] = ()

    def require_passed(self) -> StartupReport:
        if not self.passed:
            raise SovereigntyError(
                "egress gateway startup check failed: " + ", ".join(self.failures)
            )
        return self


def _pattern_value(pattern: str) -> str:
    value = pattern.strip().lower()
    if value.startswith("*."):
        value = value[1:]
    return value


def _valid_pattern(pattern: str) -> bool:
    value = _pattern_value(pattern)
    if not value or value in {".", "*"}:
        return False
    if value.startswith("."):
        value = value[1:]
    try:
        return bool(normalize_host(value)) and "." in value
    except DestinationError:
        return False


def _is_internal(pattern: str, suffixes: Sequence[str]) -> bool:
    value = _pattern_value(pattern)
    return any(pattern_matches(value, suffix) or pattern_matches(suffix, value) for suffix in suffixes)


def _allowlist_failures(settings: EgressGatewaySettings) -> tuple[str, ...]:
    failures: list[str] = []
    fqdn_patterns = settings.fqdn_patterns()
    sni_patterns = settings.sni_patterns()
    if not fqdn_patterns or not sni_patterns:
        return ("allowlist_invalid",)
    if not all(_valid_pattern(pattern) for pattern in (*fqdn_patterns, *sni_patterns)):
        failures.append("allowlist_invalid")
    suffixes = tuple(settings.armed_profile().endpoint_suffixes)
    external_fqdn = [
        pattern for pattern in fqdn_patterns if not _is_internal(pattern, suffixes)
    ]
    external_sni = [
        pattern for pattern in sni_patterns if not _is_internal(pattern, suffixes)
    ]
    if settings.sovereignty_profile == "airgap_c":
        if external_fqdn or external_sni:
            if not settings.egress_internet_proxy_enabled:
                failures.append("external_fqdn_requires_proxy")
            if not settings.allowed_methods() <= READ_ONLY_METHODS:
                failures.append("external_allowlist_requires_read_only")
    elif external_fqdn or external_sni:
        failures.append("external_fqdn_not_allowed")
    return tuple(failures)


def _flag_failures(settings: EgressGatewaySettings) -> tuple[str, ...]:
    if not all(getattr(settings, name) for name in REQUIRED_DENY_FLAGS):
        return ("unsafe_egress_flags",)
    if settings.egress_internet_proxy_enabled and settings.sovereignty_profile in {
        "airgap_a",
        "airgap_b",
    }:
        return ("internet_proxy_forbidden",)
    return ()


def _addr_failures(settings: EgressGatewaySettings) -> tuple[str, ...]:
    parsed = urlsplit(f"//{settings.egress_gateway_addr}")
    try:
        port = parsed.port
    except ValueError:
        return ("invalid_gateway_addr",)
    if not parsed.hostname or port is None or not 1 <= port <= 65535:
        return ("invalid_gateway_addr",)
    try:
        ports = settings.allowed_ports()
    except (ValueError, TypeError):
        return ("invalid_ports",)
    if not ports:
        return ("invalid_ports",)
    return ()


async def _negative_dns(
    settings: EgressGatewaySettings, resolver: DnsResolver
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    hosts = SovereigntySettings().negative_dns_hosts()
    resolved: list[str] = []
    for host in hosts:
        try:
            answers = tuple(await resolver.resolve(host))
        except Exception:  # noqa: BLE001 - resolution failure is the desired outcome
            answers = ()
        if answers:
            resolved.append(host)
    return tuple(resolved), hosts


async def run_startup_checks(
    settings: EgressGatewaySettings,
    *,
    resolver: DnsResolver | None = None,
) -> StartupReport:
    resolver = resolver or SystemResolver()
    failures: list[str] = []
    try:
        settings.armed_profile()
    except Exception:  # noqa: BLE001 - invalid profile fails closed
        failures.append("invalid_profile")
    failures.extend(_allowlist_failures(settings))
    failures.extend(_flag_failures(settings))
    failures.extend(_addr_failures(settings))
    resolved, hosts = await _negative_dns(settings, resolver)
    if resolved:
        failures.append("negative_dns_resolved")
    unique = tuple(dict.fromkeys(failures))
    return StartupReport(
        passed=not unique,
        failures=unique,
        resolved_external=resolved,
        negative_dns_hosts=hosts,
    )


def enforce_startup(report: StartupReport) -> StartupReport:
    return report.require_passed()


def parse_listen(value: str) -> tuple[str, int]:
    parsed = urlsplit(f"//{value.strip()}")
    host = parsed.hostname or "0.0.0.0"
    try:
        port = parsed.port
    except ValueError as exc:
        raise SovereigntyError("invalid egress proxy listen address") from exc
    if port is None or not 1 <= port <= 65535:
        raise SovereigntyError("invalid egress proxy listen address")
    return host, port