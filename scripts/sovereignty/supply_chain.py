"""Domain-internal supply chain invariants (Spec 10 §3.2.5).

Validates the rendered platform configuration: Harbor is the only registry,
cosign runs in key mode, Python requires hashes, npm disables install scripts,
and BuildKit never mounts the Docker socket.  Public package indexes are a
sovereignty violation even when reachable through the egress proxy.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

__all__ = [
    "SupplyChainViolation",
    "require_supply_chain",
    "validate_supply_chain",
]

EXACT_REQUIREMENTS: dict[str, str] = {
    "TIDAL_REGISTRY_MODE": "harbor",
    "TIDAL_COSIGN_MODE": "key",
    "TIDAL_PYPI_REQUIRE_HASHES": "true",
    "TIDAL_NPM_IGNORE_SCRIPTS": "true",
    "TIDAL_BUILDKIT_DOCKER_SOCKET": "false",
    "TIDAL_IMAGE_SIGNATURE_REQUIRED": "true",
}
INTERNAL_URL_KEYS = ("TIDAL_HARBOR_REGISTRY", "TIDAL_PYPI_INDEX_URL", "TIDAL_NPM_REGISTRY")
INTERNAL_HOST_SUFFIXES = (".corp.internal", ".internal", ".svc")


class SupplyChainViolation(ValueError):
    """A supply-chain control is missing or points outside the domain."""


def _is_internal_url(value: str) -> bool:
    if "://" not in value:
        # Registry references are host/path without a scheme.
        host = value.split("/", 1)[0].lower()
    else:
        host = (urlsplit(value).hostname or "").lower()
    return bool(host) and host.endswith(INTERNAL_HOST_SUFFIXES)


def validate_supply_chain(config: Mapping[str, str]) -> tuple[str, ...]:
    violations: list[str] = []
    for key, expected in EXACT_REQUIREMENTS.items():
        actual = str(config.get(key, "")).strip().lower()
        if actual != expected:
            violations.append(f"{key}={actual or 'missing'} (expected {expected})")
    for key in INTERNAL_URL_KEYS:
        value = str(config.get(key, "")).strip()
        if not value:
            violations.append(f"{key} is missing")
        elif not _is_internal_url(value):
            violations.append(f"{key}={value} is outside the domain")
    return tuple(violations)


def require_supply_chain(config: Mapping[str, str]) -> None:
    violations = validate_supply_chain(config)
    if violations:
        raise SupplyChainViolation("; ".join(violations))