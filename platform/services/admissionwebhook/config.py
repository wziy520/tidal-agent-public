"""Environment-driven configuration for the admission webhook.

Every value has a safe production default.  Missing TLS material or a missing
cosign key makes the process refuse to start rather than serve plaintext or
silently skip signature checks (fixed at boot, not per-request).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from services.admissionwebhook.policy import DEFAULT_EXEMPT_NAMESPACES, AdmissionPolicy
from services.admissionwebhook.scan import HarborScanSource
from services.admissionwebhook.signature import CosignCliVerifier
from services.mcpgateway.connectors.harbor import ScanAdmissionPolicy

ENV_PREFIX = "TIDAL_ADMISSION_"


def _get(environ: Mapping[str, str], key: str, default: str = "") -> str:
    return environ.get(f"{ENV_PREFIX}{key}", default).strip()


def _bool(environ: Mapping[str, str], key: str, default: bool) -> bool:
    raw = _get(environ, key, "").lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{ENV_PREFIX}{key} must be a boolean")


def _float(environ: Mapping[str, str], key: str, default: float) -> float:
    raw = _get(environ, key, "")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}{key} must be a number") from exc


def _int(environ: Mapping[str, str], key: str, default: int) -> int:
    raw = _get(environ, key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}{key} must be an integer") from exc


def _csv(environ: Mapping[str, str], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = _get(environ, key, "")
    if not raw:
        return default
    items = tuple(item.strip() for item in raw.split(",") if item.strip())
    return items or default


@dataclass(frozen=True)
class AdmissionWebhookSettings:
    host: str = "0.0.0.0"
    port: int = 8443
    tls_cert_file: str = ""
    tls_key_file: str = ""
    harbor_url: str = ""
    harbor_auth: str = ""
    harbor_project: str = ""
    harbor_timeout_s: float = 5.0
    scan_cache_ttl_s: float = 300.0
    scan_cache_max_entries: int = 1024
    allowed_registries: tuple[str, ...] = ()
    require_digest: bool = True
    require_signature: bool = False
    cosign_binary: str = "cosign"
    cosign_key_file: str = ""
    cosign_timeout_s: float = 10.0
    max_images: int = 16
    exempt_namespaces: tuple[str, ...] = DEFAULT_EXEMPT_NAMESPACES
    scan_require_scanned: bool = True
    scan_max_critical: int = 0
    scan_max_high: int = 0
    scan_max_medium: int | None = None
    scan_allowed_statuses: tuple[str, ...] = ("Success",)

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if bool(self.tls_cert_file) != bool(self.tls_key_file):
            raise ValueError("tls_cert_file and tls_key_file must be set together")
        if self.tls_cert_file and not Path(self.tls_cert_file).is_file():
            raise ValueError(f"TLS certificate not found: {self.tls_cert_file}")
        if self.tls_key_file and not Path(self.tls_key_file).is_file():
            raise ValueError(f"TLS key not found: {self.tls_key_file}")
        if self.require_signature and not self.cosign_key_file:
            raise ValueError("require_signature needs a cosign public key")
        if self.cosign_key_file and not Path(self.cosign_key_file).is_file():
            raise ValueError(f"cosign public key not found: {self.cosign_key_file}")
        for name in ("harbor_timeout_s", "scan_cache_ttl_s", "cosign_timeout_s"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.scan_cache_max_entries <= 0:
            raise ValueError("scan_cache_max_entries must be positive")
        if not 1 <= self.max_images <= 256:
            raise ValueError("max_images must be between 1 and 256")
        # Validate scan thresholds/statuses eagerly: a bad policy must stop the
        # process at boot, not on the first admission request.
        self.scan_policy()

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None
    ) -> AdmissionWebhookSettings:
        env = os.environ if environ is None else environ
        medium_raw = _get(env, "SCAN_MAX_MEDIUM", "")
        scan_medium = None
        if medium_raw:
            try:
                scan_medium = int(medium_raw)
            except ValueError as exc:
                raise ValueError(f"{ENV_PREFIX}SCAN_MAX_MEDIUM must be an integer") from exc
        return cls(
            host=_get(env, "HOST", "0.0.0.0") or "0.0.0.0",
            port=_int(env, "PORT", 8443),
            tls_cert_file=_get(env, "TLS_CERT_FILE"),
            tls_key_file=_get(env, "TLS_KEY_FILE"),
            harbor_url=_get(env, "HARBOR_URL"),
            harbor_auth=_get(env, "HARBOR_AUTH"),
            harbor_project=_get(env, "HARBOR_PROJECT"),
            harbor_timeout_s=_float(env, "HARBOR_TIMEOUT_S", 5.0),
            scan_cache_ttl_s=_float(env, "SCAN_CACHE_TTL_S", 300.0),
            scan_cache_max_entries=_int(env, "SCAN_CACHE_MAX_ENTRIES", 1024),
            allowed_registries=_csv(env, "ALLOWED_REGISTRIES", ()),
            require_digest=_bool(env, "REQUIRE_DIGEST", True),
            require_signature=_bool(env, "REQUIRE_SIGNATURE", False),
            cosign_binary=_get(env, "COSIGN_BINARY", "cosign") or "cosign",
            cosign_key_file=_get(env, "COSIGN_KEY_FILE"),
            cosign_timeout_s=_float(env, "COSIGN_TIMEOUT_S", 10.0),
            max_images=_int(env, "MAX_IMAGES", 16),
            exempt_namespaces=_csv(
                env, "EXEMPT_NAMESPACES", DEFAULT_EXEMPT_NAMESPACES
            ),
            scan_require_scanned=_bool(env, "SCAN_REQUIRE_SCANNED", True),
            scan_max_critical=_int(env, "SCAN_MAX_CRITICAL", 0),
            scan_max_high=_int(env, "SCAN_MAX_HIGH", 0),
            scan_max_medium=scan_medium,
            scan_allowed_statuses=_csv(env, "SCAN_ALLOWED_STATUSES", ("Success",)),
        )

    def scan_policy(self) -> ScanAdmissionPolicy:
        return ScanAdmissionPolicy(
            require_scanned=self.scan_require_scanned,
            max_critical=self.scan_max_critical,
            max_high=self.scan_max_high,
            max_medium=self.scan_max_medium,
            allowed_statuses=self.scan_allowed_statuses,
        )

    def policy(self) -> AdmissionPolicy:
        return AdmissionPolicy(
            require_digest=self.require_digest,
            require_signature=self.require_signature,
            allowed_registries=self.allowed_registries,
            max_images=self.max_images,
            exempt_namespaces=self.exempt_namespaces,
            scan_policy=self.scan_policy(),
        )

    def build_scan_source(self) -> HarborScanSource | None:
        if not self.harbor_url:
            return None
        return HarborScanSource(
            base_url=self.harbor_url,
            auth_header=self.harbor_auth,
            default_project=self.harbor_project,
            timeout_s=self.harbor_timeout_s,
            cache_ttl_s=self.scan_cache_ttl_s,
            cache_max_entries=self.scan_cache_max_entries,
        )

    def build_signature_verifier(self) -> CosignCliVerifier | None:
        if not self.cosign_key_file:
            return None
        return CosignCliVerifier(
            key_path=self.cosign_key_file,
            binary=self.cosign_binary,
            timeout_s=self.cosign_timeout_s,
        )