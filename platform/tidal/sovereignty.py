"""Data sovereignty domain model (Spec 10 section 3.2).

Pure domain logic: classification (L1-L4), zones (Z0-Z4), the default-deny
cross-zone flow matrix, export controls, application endpoint whitelisting and
the airgap profile invariants.  No I/O and no clock reads.

``DataLevel`` is owned by E1 (``tidal/models.py``).  Until that additive field
lands in the merged tree this module supplies an identical local enum so the
sovereignty workstream can be developed and tested independently; the guarded
import switches to E1's enum automatically once it exists.
"""

from __future__ import annotations

import ipaddress
from enum import Enum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tidal.errors import TidalError, ValidationError

try:  # pragma: no cover - E1 provides DataLevel in the merged tree
    from tidal.org import DataLevel  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - exercised until E1 lands
    try:
        from tidal.models import DataLevel  # type: ignore[attr-defined]
    except ImportError:

        class DataLevel(str, Enum):  # noqa: UP042 - contract mandates str, Enum
            L1 = "L1"
            L2 = "L2"
            L3 = "L3"
            L4 = "L4"


class Zone(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    Z0 = "Z0"  # public internet
    Z1 = "Z1"  # office
    Z2 = "Z2"  # research / internal services
    Z3 = "Z3"  # classified
    Z4 = "Z4"  # production OT


class SovereigntyError(TidalError, ValueError):
    """A sovereignty invariant would be violated (fail-closed)."""

    code = "sovereignty_violation"
    http_status = 403


class SovereigntyValidationError(ValidationError, ValueError):
    """Invalid classification/flow input at the domain boundary."""

    code = "validation_error"


DEFAULT_ENDPOINT_SUFFIX = ".corp.internal"
DEFAULT_NEGATIVE_DNS = ("api.openai.com", "huggingface.co", "pypi.org")

LEVEL_ORDER: dict[str, int] = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}
LEVEL_RETENTION_DAYS: dict[str, int] = {
    "L1": 30,
    "L2": 90,
    "L3": 180,
    "L4": 1095,
}
LEVEL_ALLOWED_ZONES: dict[str, frozenset[Zone]] = {
    "L1": frozenset(Zone),
    "L2": frozenset({Zone.Z1, Zone.Z2, Zone.Z4}),
    "L3": frozenset({Zone.Z2}),
    "L4": frozenset({Zone.Z3}),
}
MODE_ALLOWED_ZONES: dict[str, frozenset[Zone]] = {
    "airgap_a": frozenset({Zone.Z3}),
    "airgap_b": frozenset({Zone.Z1, Zone.Z2, Zone.Z3}),
    "airgap_c": frozenset({Zone.Z0, Zone.Z1, Zone.Z2, Zone.Z3}),
}
RND_LEVEL_MAP: dict[str, DataLevel] = {
    "L0": DataLevel.L1,
    "L1": DataLevel.L2,
    "L2": DataLevel.L3,
    "L3": DataLevel.L4,
}
DATA_CLASS_METADATA: tuple[dict[str, Any], ...] = (
    {
        "level": "L1",
        "name": "public",
        "allowed_zones": ["Z0", "Z1", "Z2", "Z3", "Z4"],
        "egress": "public_allowlist",
        "encryption": "tls_in_transit",
        "retention_days": 30,
        "approval": "none",
    },
    {
        "level": "L2",
        "name": "internal",
        "allowed_zones": ["Z1", "Z2", "Z4"],
        "egress": "internal_only",
        "encryption": "at_rest",
        "retention_days": 90,
        "approval": "none",
    },
    {
        "level": "L3",
        "name": "confidential",
        "allowed_zones": ["Z2"],
        "egress": "internal_services",
        "encryption": "envelope",
        "retention_days": 180,
        "approval": "data_owner",
    },
    {
        "level": "L4",
        "name": "restricted",
        "allowed_zones": ["Z3"],
        "egress": "none",
        "encryption": "hsm_sm",
        "retention_days": 1095,
        "approval": "dual_control",
    },
)


def _level_value(level: DataLevel | str) -> str:
    return getattr(level, "value", str(level)).upper()


def _zone_value(zone: Zone | str) -> str | None:
    value = getattr(zone, "value", str(zone)).upper()
    return value if value in Zone.__members__ else None


def level_rank(level: DataLevel | str) -> int:
    value = _level_value(level)
    try:
        return LEVEL_ORDER[value]
    except KeyError as exc:
        raise SovereigntyValidationError(f"unknown data level: {value}") from exc


def retention_days_for(level: DataLevel | str) -> int:
    value = _level_value(level)
    try:
        return LEVEL_RETENTION_DAYS[value]
    except KeyError as exc:
        raise SovereigntyValidationError(f"unknown data level: {value}") from exc


def map_rnd_level(rnd_level: str) -> DataLevel:
    """Map 大型科技制造企业's L0-L3 labels to Tidal L1-L4 (single source of truth)."""

    try:
        return RND_LEVEL_MAP[rnd_level.upper()]
    except KeyError as exc:
        raise SovereigntyValidationError(f"unknown 大型科技制造企业 data level: {rnd_level}") from exc


def _normalize_suffix(suffix: str) -> str:
    value = suffix.strip().lower().rstrip(".")
    if not value:
        raise ValueError("endpoint suffix must not be empty")
    if any(char in value for char in ("/", "*", " ")) or "://" in value:
        raise ValueError(f"invalid endpoint suffix: {suffix!r}")
    if not value.startswith("."):
        value = f".{value}"
    if value == ".":
        raise ValueError("endpoint suffix must not be empty")
    return value


class DataClass(BaseModel):
    """Classification of one data object; illegal level/zone pairs fail closed."""

    model_config = ConfigDict(frozen=True)

    level: DataLevel
    zone: Zone
    tags: frozenset[str] = Field(default_factory=frozenset)
    owner_bu: str | None = None
    retention_days: int = Field(default=90, ge=1)
    export_controlled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _default_retention(cls, data: Any) -> Any:
        if isinstance(data, dict):
            level = data.get("level")
            if data.get("retention_days") is None and level is not None:
                value = _level_value(level)
                if value in LEVEL_RETENTION_DAYS:
                    return {**data, "retention_days": LEVEL_RETENTION_DAYS[value]}
        return data

    @model_validator(mode="after")
    def _check_combination(self) -> DataClass:
        value = _level_value(self.level)
        allowed = LEVEL_ALLOWED_ZONES.get(value)
        if allowed is None:
            raise ValueError(f"unknown data level: {value}")
        if self.zone not in allowed:
            raise ValueError(
                f"data level {value} is not allowed in zone {self.zone.value}"
            )
        if self.export_controlled and value not in {"L3", "L4"}:
            raise ValueError("export-controlled data must be L3 or L4")
        return self

    @property
    def level_value(self) -> str:
        return _level_value(self.level)


class ExportControl(BaseModel):
    """Export-control metadata; a controlled item must state its basis."""

    model_config = ConfigDict(frozen=True)

    controlled: bool = False
    eccn: str | None = None
    itar: bool = False
    destination_countries: frozenset[str] = Field(default_factory=frozenset)
    license_ids: frozenset[str] = Field(default_factory=frozenset)

    @model_validator(mode="after")
    def _check_basis(self) -> ExportControl:
        if self.controlled and not (self.eccn or self.itar):
            raise ValueError("controlled data requires an ECCN or ITAR basis")
        return self


class SovereigntyProfile(BaseModel):
    """Airgap profile.  ``external_fallback`` and global telemetry are banned."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["airgap_a", "airgap_b", "airgap_c"]
    allowed_zones: frozenset[Zone]
    endpoint_suffixes: frozenset[str]
    telemetry_local_only: bool = True
    external_fallback: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize_inputs(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("external_fallback"):
            raise ValueError("external_fallback is forbidden by data sovereignty")
        if data.get("telemetry_local_only") is False:
            raise ValueError("telemetry must be local-only")
        suffixes = data.get("endpoint_suffixes")
        if isinstance(suffixes, str):
            suffixes = (suffixes,)
        if suffixes is not None:
            normalized = frozenset(_normalize_suffix(item) for item in suffixes)
            if not normalized:
                raise ValueError("endpoint_suffixes must not be empty")
            return {**data, "endpoint_suffixes": normalized}
        return data

    @model_validator(mode="after")
    def _check_invariants(self) -> SovereigntyProfile:
        allowed_for_mode = MODE_ALLOWED_ZONES[self.mode]
        if not self.allowed_zones:
            raise ValueError("allowed_zones must not be empty")
        if not self.allowed_zones <= allowed_for_mode:
            extra = sorted(zone.value for zone in self.allowed_zones - allowed_for_mode)
            raise ValueError(f"zones {extra} are not allowed in mode {self.mode}")
        return self


class FlowDecision(BaseModel):
    """Result of a cross-zone flow check.  Approvals are never auto-granted."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str
    required_approvals: tuple[str, ...] = ()
    hard_deny: bool = False


@runtime_checkable
class FlowSubject(Protocol):
    """Structural view of E1's ``PrincipalAttributes`` used by flow checks."""

    uid: str
    bu: str
    clearance: DataLevel
    projects: frozenset[str]
    status: str


def _subject_licenses(subject: object) -> frozenset[str]:
    return frozenset(getattr(subject, "export_license_ids", frozenset()) or ())


def _approval(reason: str, *approvals: str, hard: bool = False) -> FlowDecision:
    return FlowDecision(
        allowed=False,
        reason=reason,
        required_approvals=tuple(approvals),
        hard_deny=hard,
    )


def check_flow(
    src: DataClass,
    dst_zone: Zone | str,
    subject: FlowSubject,
) -> FlowDecision:
    """Default-deny cross-zone flow decision for ``src`` into ``dst_zone``."""

    dst_value = _zone_value(dst_zone)
    if dst_value is None:
        return _approval("unknown_zone", hard=True)
    dst = Zone(dst_value)

    status = str(getattr(subject, "status", "active")).lower()
    if status != "active":
        return _approval("subject_inactive", hard=True)

    if level_rank(getattr(subject, "clearance", DataLevel.L1)) < level_rank(src.level):
        return _approval("clearance_insufficient", hard=True)

    owner_bu = src.owner_bu
    subject_bu = getattr(subject, "bu", None)
    cross_bu = bool(owner_bu and owner_bu != subject_bu)
    if src.export_controlled and not _subject_licenses(subject):
        return _approval("export_control_denied", hard=True)

    # P2-14: staying inside the source zone (and BU) is not an export.  This
    # precedes the export-control destination rule so licensed L3 data legally
    # residing in Z2 is not rendered permanently unreadable.
    if src.zone is dst and not cross_bu:
        return FlowDecision(allowed=True, reason="same_zone")

    if src.export_controlled and dst is not Zone.Z3:
        return _approval("export_control_denied", hard=True)

    # Z3 -> Z2 is the only studied downgrade path (content cleaning + dual
    # approval); every other L4 destination is a hard denial.
    if (
        src.level_value == "L4"
        and dst is not Zone.Z3
        and not (src.zone is Zone.Z3 and dst is Zone.Z2)
    ):
        return _approval("l4_cross_domain_denied", hard=True)

    if cross_bu:
        if src.level_value == "L4":
            return _approval("cross_bu_denied", hard=True)
        return _approval(
            "cross_bu_approval_required", "source_bu_owner", "security"
        )

    return _matrix_decision(src, dst)


def _matrix_decision(src: DataClass, dst: Zone) -> FlowDecision:
    level = src.level_value
    tags = {tag.lower() for tag in src.tags}
    pair = (src.zone, dst)

    if pair == (Zone.Z0, Zone.Z1):
        return FlowDecision(allowed=True, reason="proxy_only")
    if pair in {(Zone.Z0, Zone.Z2), (Zone.Z0, Zone.Z3), (Zone.Z0, Zone.Z4)}:
        return _approval("zone_mismatch", hard=True)

    if pair == (Zone.Z1, Zone.Z0):
        if level == "L1":
            return FlowDecision(allowed=True, reason="public_release")
        return _approval("approval_required", "data_owner", "security")

    if pair == (Zone.Z1, Zone.Z2):
        if level == "L3":
            return _approval("approval_required", "data_owner")
        return FlowDecision(allowed=True, reason="gateway_dlp")
    if pair in {(Zone.Z1, Zone.Z3), (Zone.Z1, Zone.Z4)}:
        return _approval("zone_mismatch", hard=True)

    if pair == (Zone.Z2, Zone.Z0):
        if level == "L1" and {"approved_for_public", "public_release"} & tags:
            return FlowDecision(allowed=True, reason="public_release")
        return _approval("approval_required", "data_owner", "security")

    if pair == (Zone.Z2, Zone.Z1):
        if level == "L1":
            return FlowDecision(allowed=True, reason="public_release")
        if "aggregated" not in tags:
            return _approval("raw_data_cross_domain_denied", hard=True)
        if level == "L3":
            return _approval("approval_required", "data_owner")
        return FlowDecision(allowed=True, reason="aggregated_report")

    if pair == (Zone.Z2, Zone.Z3):
        return _approval("approval_required", "data_owner", "security")

    if pair == (Zone.Z2, Zone.Z4):
        if "signed_release" in tags:
            return FlowDecision(allowed=True, reason="signed_release")
        return _approval("signed_release_required", hard=True)

    if pair == (Zone.Z3, Zone.Z2):
        if "declassified" in tags:
            return _approval("approval_required", "data_owner", "security")
        return _approval("declassification_required", hard=True)
    if src.zone is Zone.Z3:
        return _approval("zone_mismatch", hard=True)

    if pair == (Zone.Z4, Zone.Z2):
        if "aggregated_telemetry" in tags:
            return FlowDecision(allowed=True, reason="aggregated_telemetry")
        return _approval("raw_ot_data_denied", hard=True)
    if src.zone is Zone.Z4:
        return _approval("zone_mismatch", hard=True)

    return _approval("cross_zone_denied", hard=True)


def endpoint_allowed(url: str, profile: SovereigntyProfile) -> bool:
    """Return True only for mock or allowlisted internal model endpoints."""

    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme == "mock":
        return bool(parts.hostname or parts.path)
    if scheme not in {"http", "https"}:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.query or parts.fragment:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or any(char in host for char in ("/", " ", "\t")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    for suffix in profile.endpoint_suffixes:
        if host == suffix.lstrip(".") or host.endswith(suffix):
            return True
    return False


def default_profile(
    mode: Literal["airgap_a", "airgap_b", "airgap_c"] = "airgap_b",
    suffixes: tuple[str, ...] = (DEFAULT_ENDPOINT_SUFFIX,),
) -> SovereigntyProfile:
    return SovereigntyProfile(
        mode=mode,
        allowed_zones=MODE_ALLOWED_ZONES[mode],
        endpoint_suffixes=frozenset(suffixes),
    )


def _split_csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


class SovereigntySettings(BaseSettings):
    """Environment configuration (``TIDAL_*``) for the sovereignty profile."""

    model_config = SettingsConfigDict(
        env_prefix="TIDAL_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    sovereignty_profile: Literal["airgap_a", "airgap_b", "airgap_c"] = "airgap_b"
    model_endpoint_suffixes: str = DEFAULT_ENDPOINT_SUFFIX
    dns_negative_check: str = ",".join(DEFAULT_NEGATIVE_DNS)
    egress_gateway_addr: str = "egress-gateway.tidal-system:8443"
    audit_worm_bucket: str = "tidal-audit-worm"
    merkle_signing_key_ref: str = "kms://tidal/audit-merkle"

    def suffixes(self) -> tuple[str, ...]:
        items = _split_csv(self.model_endpoint_suffixes)
        return items or (DEFAULT_ENDPOINT_SUFFIX,)

    def negative_dns_hosts(self) -> tuple[str, ...]:
        return _split_csv(self.dns_negative_check) or DEFAULT_NEGATIVE_DNS

    def profile(self) -> SovereigntyProfile:
        return default_profile(self.sovereignty_profile, self.suffixes())


__all__ = [
    "DATA_CLASS_METADATA",
    "DEFAULT_ENDPOINT_SUFFIX",
    "DEFAULT_NEGATIVE_DNS",
    "RND_LEVEL_MAP",
    "DataClass",
    "DataLevel",
    "ExportControl",
    "FlowDecision",
    "FlowSubject",
    "LEVEL_ALLOWED_ZONES",
    "LEVEL_RETENTION_DAYS",
    "SovereigntyError",
    "SovereigntyProfile",
    "SovereigntySettings",
    "Zone",
    "check_flow",
    "default_profile",
    "endpoint_allowed",
    "level_rank",
    "map_rnd_level",
    "retention_days_for",
]