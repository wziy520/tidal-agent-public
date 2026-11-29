"""Principal attribute assembly from active org relationships (E1).

Kept separate from :mod:`tidal.org` so the frozen org models stay compact;
all inputs are already-validated domain objects and ``now`` is injected.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from tidal.org import (
    Clearance,
    DataLevel,
    Membership,
    OrgKind,
    OrgUnit,
    PrincipalAttributes,
    ProjectGrant,
)


def build_principal(
    *,
    uid: str,
    now: datetime,
    role: str | None = None,
    roles: frozenset[str] | set[str] | tuple[str, ...] = frozenset(),
    org_unit: OrgUnit | None = None,
    org_unit_chain: tuple[OrgUnit, ...] | list[OrgUnit] = (),
    membership: Membership | None = None,
    grants: tuple[ProjectGrant, ...] | list[ProjectGrant] = (),
    clearances: tuple[Clearance, ...] | list[Clearance] = (),
    nationality: str | None = None,
    residency: str | None = None,
    export_license_ids: frozenset[str] = frozenset(),
    employment_type: str | None = None,
    status: Literal["active", "suspended", "terminated"] | None = None,
) -> PrincipalAttributes:
    """Assemble policy attributes from relationships active at ``now``.

    ``org_unit_chain`` should carry the unit's ancestors (root first).  With
    it, BU/division/department labels are derived from each node's ``kind``
    instead of positional path indices, so legal skipped levels
    (``GROUP->BG->BU`` or ``GROUP->BU``) cannot mislabel the principal.
    """

    _require_aware(now)
    active_grants = [grant for grant in grants if grant.is_active(now)]
    if status is None:
        status = _status_from_membership(membership, now)
    chain = tuple(org_unit_chain)
    if chain and org_unit is not None and org_unit not in chain:
        chain = (*chain, org_unit)
    org_path, bu, division, department = _org_fields(
        org_unit.path if org_unit is not None else "", chain
    )
    clearance, scoped = _effective_clearance(clearances, now)
    return PrincipalAttributes(
        uid=uid,
        org_path=org_path,
        bu=bu,
        division=division,
        department=department,
        roles=_role_set(role, roles),
        clearance=clearance,
        clearances=scoped,
        projects=frozenset(grant.project_id for grant in active_grants),
        need_to_know=frozenset(
            grant.project_id for grant in active_grants if grant.need_to_know
        ),
        nationality=nationality,
        residency=residency,
        export_license_ids=export_license_ids,
        employment_type=employment_type or _employment(membership),
        status=status,
    )


def _role_set(
    role: str | None, roles: frozenset[str] | set[str] | tuple[str, ...]
) -> frozenset[str]:
    result = set(roles)
    if role is not None:
        result.add(role)
    return frozenset(result)


def _effective_clearance(
    clearances: tuple[Clearance, ...] | list[Clearance], now: datetime
) -> tuple[DataLevel, dict[str, DataLevel]]:
    scoped: dict[str, DataLevel] = {}
    for item in clearances:
        if not item.is_active(now):
            continue
        current = scoped.get(item.scope)
        if current is None or item.level.rank > current.rank:
            scoped[item.scope] = item.level
    if not scoped:
        return DataLevel.L1, {}
    return max(scoped.values(), key=lambda level: level.rank), scoped


def _employment(membership: Membership | None) -> str:
    return membership.employment_type if membership is not None else "full_time"


def _org_fields(
    path: str, chain: tuple[OrgUnit, ...] | list[OrgUnit] = ()
) -> tuple[str, str, str | None, str | None]:
    if chain:
        by_kind: dict[OrgKind, str] = {}
        for unit in chain:
            by_kind[unit.kind] = unit.code
        return (
            path,
            by_kind.get(OrgKind.BU, ""),
            by_kind.get(OrgKind.DIVISION),
            by_kind.get(OrgKind.DEPT),
        )
    parts = path.split("/") if path else []
    bu = parts[1] if len(parts) > 1 else ""
    division = parts[2] if len(parts) > 2 else None
    department = parts[3] if len(parts) > 3 else None
    return path, bu, division, department


def _status_from_membership(
    membership: Membership | None, now: datetime
) -> Literal["active", "suspended", "terminated"]:
    # Fail closed: an identity without an active membership row (never hired,
    # offboarded, or missing in the directory) is not an active subject.
    if membership is None:
        return "suspended"
    if membership.status == "terminated":
        return "terminated"
    if membership.status == "suspended":
        return "suspended"
    if now < membership.valid_from:
        return "suspended"
    if membership.valid_to is not None and now >= membership.valid_to:
        return "terminated"
    return "active"


def _require_aware(value: datetime, field: str = "now") -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")