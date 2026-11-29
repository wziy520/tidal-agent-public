"""Two-layer tenancy helpers and namespace-pool contract (E1).

Governance tenants are BU/division sized (Capsule/Tenant); execution
namespaces are department/section sized and pooled.  Employees are identity
and quota subjects, never one namespace each (Spec 10 §2.2.1).
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.errors import QuotaExceeded
from tidal.org import DataLevel, OrgKind, OrgUnit

_NAME_MAX = 63
_NAME_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_SANITIZE = re.compile(r"[^a-z0-9-]+")


class TenantLayer(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    GOVERNANCE = "governance"
    EXECUTION = "execution"
    DEDICATED = "dedicated"


class NamespaceSpec(BaseModel):
    """Desired execution/governance namespace and its platform labels."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=_NAME_MAX)
    layer: TenantLayer
    org_path: str = ""
    bu: str = ""
    division: str | None = None
    department: str | None = None
    cost_center: str | None = None
    data_domain: str | None = None
    clearance: DataLevel = DataLevel.L2
    export_control: bool = False
    managed_by: Literal["tidal"] = "tidal"

    @model_validator(mode="after")
    def _validate_name(self) -> NamespaceSpec:
        if not _NAME_PATTERN.fullmatch(self.name):
            raise ValueError("namespace name must be a DNS-1123 label")
        return self

    def labels(self) -> dict[str, str]:
        labels = {
            "tidal.io/managed-by": self.managed_by,
            "tidal.io/org-path": self.org_path,
            "tidal.io/bu": self.bu,
            "tidal.io/clearance": self.clearance.value,
            "tidal.io/export-control": str(self.export_control).lower(),
        }
        optional = {
            "tidal.io/division": self.division,
            "tidal.io/department": self.department,
            "tidal.io/cost-center": self.cost_center,
            "tidal.io/data-domain": self.data_domain,
        }
        labels.update({key: value for key, value in optional.items() if value})
        return labels


class NamespacePoolExhausted(QuotaExceeded):
    """No execution namespace can be leased without exceeding the hard cap."""

    code = "namespace_pool_exhausted"

    def __init__(self, message: str = "namespace pool exhausted") -> None:
        super().__init__(message)


class NamespacePoolConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    min_warm: int = Field(default=20, ge=0)
    max_namespaces: int = Field(default=5000, gt=0)
    idle_ttl_s: int = Field(default=900, ge=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> NamespacePoolConfig:
        if self.min_warm > self.max_namespaces:
            raise ValueError("min_warm must not exceed max_namespaces")
        return self


class PoolStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int = Field(ge=0)
    in_use: int = Field(ge=0)
    warm: int = Field(ge=0)
    max_namespaces: int = Field(gt=0)

    @property
    def exhausted(self) -> bool:
        return self.total >= self.max_namespaces and self.warm == 0


class NamespaceLease(BaseModel):
    """A bound namespace lease; ``release`` is performed by the pool service."""

    model_config = ConfigDict(frozen=True)

    spec: NamespaceSpec
    task_id: str | None = None
    service_account: str | None = None
    network_policy: str | None = None
    dedicated: bool = False
    acquired_at: datetime

    @property
    def name(self) -> str:
        return self.spec.name


def sanitize_code(value: str, *, fallback: str = "unit") -> str:
    """Map arbitrary org codes to a DNS-1123 fragment."""

    lowered = _SANITIZE.sub("-", value.strip().lower()).strip("-")
    return lowered[:40] or fallback


def governance_namespace(unit: OrgUnit) -> str:
    prefix = {
        OrgKind.GROUP: "group",
        OrgKind.BG: "bg",
        OrgKind.BU: "bu",
        OrgKind.DIVISION: "div",
        OrgKind.DEPT: "dept",
        OrgKind.SECTION: "team",
    }[unit.kind]
    return _checked(f"tidal-{prefix}-{sanitize_code(unit.code)}")


def execution_namespace(unit: OrgUnit) -> str:
    """Return the pooled execution namespace for a dept/section unit."""

    if unit.kind is OrgKind.SECTION:
        return _checked(f"tidal-team-{sanitize_code(unit.code)}")
    if unit.kind is OrgKind.DEPT:
        return _checked(f"tidal-dept-{sanitize_code(unit.code)}")
    if unit.kind is OrgKind.DIVISION:
        return _checked(f"tidal-div-{sanitize_code(unit.code)}")
    raise ValueError(f"{unit.kind.value} is a governance tenant, not an execution unit")


def dedicated_namespace(uid: str) -> str:
    """Reserved single-user namespace (L4 / dedicated quota only)."""

    return _checked(f"tidal-u-{sanitize_code(uid, fallback='user')}")


def dedicated_user_namespace(uid: str) -> str:
    """Alias kept for callers that use the spec wording."""

    return dedicated_namespace(uid)


def requires_dedicated_namespace(level: DataLevel) -> bool:
    return level is DataLevel.L4


def _layer_for(unit: OrgUnit) -> TenantLayer:
    if unit.kind in {OrgKind.GROUP, OrgKind.BG, OrgKind.BU}:
        return TenantLayer.GOVERNANCE
    return TenantLayer.EXECUTION


def _checked(name: str) -> str:
    if len(name) > _NAME_MAX or not _NAME_PATTERN.fullmatch(name):
        raise ValueError(f"invalid namespace name: {name!r}")
    return name


def hierarchy_fields(
    unit: OrgUnit, ancestors: tuple[OrgUnit, ...] | list[OrgUnit] = ()
) -> tuple[str, str | None, str | None]:
    """Return ``(bu, division, department)`` by ancestor ``kind``, not position.

    ``ALLOWED_CHILD_KINDS`` permits skipped levels (``GROUP->BG->BU`` and
    ``GROUP->BU``); positional path parsing would then label a BG as the BU.
    Callers that cannot supply the chain get an empty BU rather than a wrong
    one, which fails closed for band/quota matching.
    """

    if not ancestors:
        # Compatibility fallback for callers that only hold the unit itself.
        parts = unit.path.split("/")
        return (
            parts[1]
            if len(parts) > 1
            else (unit.code if unit.kind is OrgKind.BU else ""),
            parts[2] if len(parts) > 2 else None,
            parts[3] if len(parts) > 3 else None,
        )
    by_kind: dict[OrgKind, str] = {}
    for node in (*ancestors, unit):
        by_kind[node.kind] = node.code
    return (
        by_kind.get(OrgKind.BU, ""),
        by_kind.get(OrgKind.DIVISION),
        by_kind.get(OrgKind.DEPT),
    )


def namespace_spec_for_unit(
    unit: OrgUnit,
    *,
    clearance: DataLevel = DataLevel.L2,
    export_controlled: bool = False,
    cost_center: str | None = None,
    ancestors: tuple[OrgUnit, ...] | list[OrgUnit] = (),
) -> NamespaceSpec:
    """Build the namespace spec for an org unit at the correct layer."""

    layer = _layer_for(unit)
    name = (
        governance_namespace(unit)
        if layer is TenantLayer.GOVERNANCE
        else execution_namespace(unit)
    )
    bu, division, department = hierarchy_fields(unit, ancestors)
    return NamespaceSpec(
        name=name,
        layer=layer,
        org_path=unit.path,
        bu=bu,
        division=division,
        department=department,
        cost_center=cost_center if cost_center is not None else unit.cost_center,
        data_domain=unit.data_domain,
        clearance=clearance,
        export_control=export_controlled,
    )


def dedicated_namespace_spec(
    uid: str,
    *,
    org_unit: OrgUnit | None = None,
    ancestors: tuple[OrgUnit, ...] | list[OrgUnit] = (),
    clearance: DataLevel = DataLevel.L4,
    export_controlled: bool = True,
    cost_center: str | None = None,
) -> NamespaceSpec:
    path = org_unit.path if org_unit is not None else ""
    if org_unit is not None:
        bu, division, department = hierarchy_fields(org_unit, ancestors)
    else:
        bu, division, department = "", None, None
    return NamespaceSpec(
        name=dedicated_namespace(uid),
        layer=TenantLayer.DEDICATED,
        org_path=path,
        bu=bu,
        division=division,
        department=department,
        cost_center=cost_center
        if cost_center is not None
        else (org_unit.cost_center if org_unit is not None else None),
        data_domain=org_unit.data_domain if org_unit is not None else None,
        clearance=clearance,
        export_control=export_controlled,
    )


def task_service_account(task_id: str) -> str:
    """Per-task ServiceAccount: ``task-<task_id[:8]>``."""

    token = sanitize_code(task_id[:8], fallback="task")
    return _checked(f"task-{token}")


def task_network_policy_name(task_id: str) -> str:
    token = sanitize_code(task_id[:8], fallback="task")
    return _checked(f"task-{token}-netpol")