"""Model gateway sovereignty startup checks (Spec 10 §3.2.3).

Three invariants are enforced before the gateway is allowed to become ready:

1. every non-mock ``base_url`` matches the internal endpoint suffix allowlist;
2. the offline/telemetry environment variables are present and correct;
3. a negative DNS probe for well-known external hosts resolves to nothing.

Any violation raises :class:`SovereigntyError`, which the process treats as a
startup failure.  The module intentionally does not modify E3-owned settings or
schemas; callers pass an already-loaded :class:`EndpointSet`.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from tidal.sovereignty import (
    DEFAULT_NEGATIVE_DNS,
    SovereigntyError,
    SovereigntyProfile,
    endpoint_allowed,
)

__all__ = [
    "DnsCheck",
    "DnsNegativeReport",
    "OfflineEnvReport",
    "SovereigntyStartupReport",
    "guard_startup",
    "negative_dns_check",
    "validate_endpoints",
    "validate_offline_env",
]

Resolver = Callable[[str], Sequence[str]]

REQUIRED_OFFLINE_ENV: dict[str, str] = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "DO_NOT_TRACK": "1",
    "ANONYMIZED_TELEMETRY": "false",
}


class DnsCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    host: str
    addresses: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return bool(self.addresses)


class DnsNegativeReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    checks: tuple[DnsCheck, ...] = ()
    resolved: tuple[str, ...] = ()
    passed: bool

    def require_passed(self) -> DnsNegativeReport:
        if not self.passed:
            raise SovereigntyError(
                "external DNS resolved: " + ", ".join(self.resolved)
            )
        return self


class OfflineEnvReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    missing: tuple[str, ...] = ()
    incorrect: tuple[str, ...] = ()
    passed: bool

    def require_passed(self) -> OfflineEnvReport:
        if not self.passed:
            details = [*self.missing, *self.incorrect]
            raise SovereigntyError(
                "offline environment is not enforced: " + ", ".join(details)
            )
        return self


class SovereigntyStartupReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile_mode: str
    endpoint_names: tuple[str, ...]
    offline_env: OfflineEnvReport
    dns: DnsNegativeReport
    passed: bool

    def require_passed(self) -> SovereigntyStartupReport:
        if not self.passed:
            raise SovereigntyError("sovereignty startup self-check failed")
        return self


def validate_endpoints(
    endpoint_set: Any, profile: SovereigntyProfile
) -> tuple[str, ...]:
    """Reject any enabled non-mock endpoint that leaves the internal domain."""

    offending: list[str] = []
    accepted: list[str] = []
    for endpoint in getattr(endpoint_set, "endpoints", ()):
        base_url = str(getattr(endpoint, "base_url", ""))
        name = str(getattr(endpoint, "name", "endpoint"))
        if getattr(endpoint, "mock", False) or base_url.startswith("mock://"):
            accepted.append(name)
            continue
        if not endpoint_allowed(base_url, profile):
            offending.append(f"{name}={base_url}")
        else:
            accepted.append(name)
    if offending:
        raise SovereigntyError(
            "external model endpoint forbidden: " + ", ".join(offending)
        )
    return tuple(accepted)


def validate_offline_env(
    environ: Mapping[str, str] | None = None,
) -> OfflineEnvReport:
    environ = os.environ if environ is None else environ
    missing: list[str] = []
    incorrect: list[str] = []
    for key, expected in REQUIRED_OFFLINE_ENV.items():
        actual = environ.get(key)
        if actual is None or not actual.strip():
            missing.append(key)
        elif actual.strip().lower() != expected:
            incorrect.append(f"{key}={actual}")
    report = OfflineEnvReport(
        missing=tuple(missing),
        incorrect=tuple(incorrect),
        passed=not missing and not incorrect,
    )
    if not report.passed:
        details = [*report.missing, *report.incorrect]
        raise SovereigntyError(
            "offline environment is not enforced: " + ", ".join(details)
        )
    return report


def _system_resolve(host: str) -> tuple[str, ...]:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return ()
    return tuple(sorted({info[4][0] for info in infos}))


def negative_dns_check(
    hosts: Sequence[str],
    *,
    resolver: Resolver | None = None,
) -> DnsNegativeReport:
    """Run the negative DNS probe; any answer means external DNS is reachable."""

    resolve = resolver or _system_resolve
    checks: list[DnsCheck] = []
    resolved: list[str] = []
    for host in hosts:
        try:
            addresses = tuple(str(item) for item in resolve(host) or ())
        except Exception:  # noqa: BLE001 - resolution failure is the desired state
            addresses = ()
        checks.append(DnsCheck(host=host, addresses=addresses))
        if addresses:
            resolved.append(host)
    return DnsNegativeReport(
        checks=tuple(checks),
        resolved=tuple(resolved),
        passed=not resolved,
    )


def guard_startup(
    *,
    endpoint_set: Any,
    profile: SovereigntyProfile,
    environ: Mapping[str, str] | None = None,
    resolver: Resolver | None = None,
    negative_hosts: Sequence[str] = DEFAULT_NEGATIVE_DNS,
    require_offline_env: bool = True,
) -> SovereigntyStartupReport:
    """Run every startup invariant and return a report or raise."""

    names = validate_endpoints(endpoint_set, profile)
    offline = (
        validate_offline_env(environ)
        if require_offline_env
        else OfflineEnvReport(passed=True)
    )
    offline.require_passed()
    dns = negative_dns_check(negative_hosts, resolver=resolver)
    dns.require_passed()
    return SovereigntyStartupReport(
        profile_mode=profile.mode,
        endpoint_names=names,
        offline_env=offline,
        dns=dns,
        passed=True,
    )