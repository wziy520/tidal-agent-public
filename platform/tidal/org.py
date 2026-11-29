"""Hierarchical organisation, membership, project grants and clearance (E1).

Pure domain module: frozen Pydantic models, clock injected via ``now``
parameters and no I/O.  ``OrgUnit`` paths encode the governance hierarchy
(``group/bu/division/dept/section``); employees are identity/quota subjects
rather than Kubernetes namespaces (Spec 10 §2.2.1–2.2.2).
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tidal.errors import ValidationError

_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PATH_MAX = 512


class OrgKind(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    GROUP = "group"
    BG = "bg"
    BU = "bu"
    DIVISION = "division"
    DEPT = "dept"
    SECTION = "section"


class DataLevel(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"

    @property
    def rank(self) -> int:
        return _LEVEL_RANK[self]

    @classmethod
    def from_rank(cls, rank: int) -> DataLevel:
        return _RANK_LEVEL[_clamp_rank(rank)]


_LEVEL_RANK = {DataLevel.L1: 1, DataLevel.L2: 2, DataLevel.L3: 3, DataLevel.L4: 4}
_RANK_LEVEL = {rank: level for level, rank in _LEVEL_RANK.items()}


def _clamp_rank(rank: int) -> int:
    return min(4, max(1, rank))


#: Kind hierarchy: a parent may only contain these immediate child kinds.
ALLOWED_CHILD_KINDS: dict[OrgKind, frozenset[OrgKind]] = {
    OrgKind.GROUP: frozenset({OrgKind.BG, OrgKind.BU}),
    OrgKind.BG: frozenset({OrgKind.BU, OrgKind.DIVISION}),
    OrgKind.BU: frozenset({OrgKind.DIVISION, OrgKind.DEPT}),
    OrgKind.DIVISION: frozenset({OrgKind.DEPT}),
    OrgKind.DEPT: frozenset({OrgKind.SECTION}),
    OrgKind.SECTION: frozenset(),
}


def _parse_path(path: str) -> tuple[str, ...]:
    if not path or len(path) > _PATH_MAX:
        raise ValueError("path must be 1..512 characters")
    if path.startswith("/") or path.endswith("/") or "//" in path:
        raise ValueError("path must not have empty segments")
    parts = tuple(path.split("/"))
    for part in parts:
        if part in {".", ".."} or not _PATH_SEGMENT.fullmatch(part):
            raise ValueError(f"invalid path segment: {part!r}")
    return parts


class OrgUnit(BaseModel):
    """One node of the governance tree (frozen)."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=128)
    parent_id: str | None = Field(default=None, max_length=128)
    kind: OrgKind
    name: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1, max_length=_PATH_MAX)
    cost_center: str | None = Field(default=None, max_length=128)
    data_domain: str | None = Field(default=None, max_length=128)
    sovereignty_profile: str | None = Field(default=None, max_length=64)
    status: Literal["active", "archived"] = "active"

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        parts = _parse_path(value)
        if not parts:
            raise ValueError("path must not be empty")
        return value

    @model_validator(mode="after")
    def _validate_self_consistency(self) -> OrgUnit:
        if self.parent_id is not None and self.parent_id == self.id:
            raise ValueError("an org unit cannot be its own parent")
        parts = _parse_path(self.path)
        if self.parent_id is None and len(parts) != 1:
            raise ValueError("root org units must have a single-segment path")
        if self.parent_id is not None and len(parts) < 2:
            raise ValueError("non-root org units need a hierarchical path")
        return self

    @property
    def code(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def depth(self) -> int:
        return len(self.path.split("/"))

    def is_ancestor_of(self, other: OrgUnit) -> bool:
        return other.id != self.id and other.path.startswith(f"{self.path}/")

    def is_descendant_of(self, other: OrgUnit) -> bool:
        return other.is_ancestor_of(self)

    def with_status(self, status: Literal["active", "archived"]) -> OrgUnit:
        return self.model_copy(update={"status": status})


class Membership(BaseModel):
    """Employment relationship between a person and one home org unit."""

    model_config = ConfigDict(frozen=True)

    uid: str = Field(min_length=1, max_length=128)
    org_unit_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=200)
    employment_type: Literal["full_time", "contractor", "intern"] = "full_time"
    valid_from: datetime
    valid_to: datetime | None = None
    status: Literal["active", "suspended", "terminated"] = "active"

    @model_validator(mode="after")
    def _validate_window(self) -> Membership:
        _require_aware(self.valid_from, "valid_from")
        if self.valid_to is not None:
            _require_aware(self.valid_to, "valid_to")
            if self.valid_to <= self.valid_from:
                raise ValueError("valid_to must be after valid_from")
        return self

    def is_active(self, now: datetime) -> bool:
        _require_aware(now)
        if self.status != "active" or now < self.valid_from:
            return False
        return self.valid_to is None or now < self.valid_to

    def with_status(
        self,
        status: Literal["active", "suspended", "terminated"],
        *,
        now: datetime | None = None,
    ) -> Membership:
        updates: dict[str, object] = {"status": status}
        if status == "terminated" and now is not None:
            _require_aware(now)
            updates["valid_to"] = now
        return self.model_copy(update=updates)


class ProjectGrant(BaseModel):
    """Time-bounded project-scoped data authorisation (matrix organisation)."""

    model_config = ConfigDict(frozen=True)

    uid: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    role: Literal["viewer", "contributor", "reviewer", "owner"] = "viewer"
    data_levels: frozenset[DataLevel] = Field(min_length=1)
    need_to_know: bool = False
    sponsor: str = Field(min_length=1, max_length=128)
    expires_at: datetime

    @model_validator(mode="after")
    def _validate_expiry(self) -> ProjectGrant:
        _require_aware(self.expires_at, "expires_at")
        return self

    def is_active(self, now: datetime) -> bool:
        _require_aware(now)
        return now < self.expires_at

    def covers(self, level: DataLevel) -> bool:
        return level in self.data_levels

    def allows(self, level: DataLevel, *, write: bool = False) -> bool:
        if not self.covers(level):
            return False
        return not write or self.role != "viewer"

    def revoked(self, now: datetime) -> ProjectGrant:
        _require_aware(now)
        return self.model_copy(update={"expires_at": now})


class Clearance(BaseModel):
    """Security clearance scoped to a data domain/scope, time-bounded."""

    model_config = ConfigDict(frozen=True)

    uid: str = Field(min_length=1, max_length=128)
    level: DataLevel
    scope: str = Field(min_length=1, max_length=128)
    basis: str = Field(min_length=1, max_length=256)
    reviewed_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def _validate_window(self) -> Clearance:
        _require_aware(self.reviewed_at, "reviewed_at")
        _require_aware(self.expires_at, "expires_at")
        if self.expires_at <= self.reviewed_at:
            raise ValueError("expires_at must be after reviewed_at")
        return self

    def is_active(self, now: datetime) -> bool:
        _require_aware(now)
        # A pre-registered review (reviewed_at in the future) is not yet
        # effective; only granted, unexpired clearances count.
        return self.reviewed_at <= now < self.expires_at

    def covers(self, level: DataLevel) -> bool:
        return self.level.rank >= level.rank


class PrincipalAttributes(BaseModel):
    """Policy input describing the requesting subject (never credentials)."""

    model_config = ConfigDict(frozen=True)

    uid: str = Field(min_length=1, max_length=128)
    org_path: str = ""
    bu: str = ""
    division: str | None = None
    department: str | None = None
    roles: frozenset[str] = frozenset()
    clearance: DataLevel = DataLevel.L1
    #: Active clearances keyed by their scope (data domain / project).  The
    #: scalar ``clearance`` stays the maximum for legacy callers, but any
    #: scope-aware decision must use :meth:`has_clearance` with a scope so a
    #: project-scoped clearance cannot be replayed for another domain.
    clearances: dict[str, DataLevel] = Field(default_factory=dict)
    projects: frozenset[str] = frozenset()
    need_to_know: frozenset[str] = frozenset()
    nationality: str | None = Field(default=None, max_length=64)
    residency: str | None = Field(default=None, max_length=64)
    export_license_ids: frozenset[str] = frozenset()
    employment_type: str = "full_time"
    status: Literal["active", "suspended", "terminated"] = "active"

    def rbac_allows(self, required: frozenset[str]) -> bool:
        return bool(self.roles & required)

    def has_clearance(self, level: DataLevel, scope: str | None = None) -> bool:
        """Check clearance, honouring the clearance's scope when supplied.

        Without a scope the legacy maximum is used (kept for callers that have
        not been migrated yet); once a resource scope is known the per-scope
        map is authoritative and an absent scope grants nothing above L1.
        """

        if scope is None:
            return self.clearance.rank >= level.rank
        granted = self.clearances.get(scope, DataLevel.L1)
        return granted.rank >= level.rank

    def clearance_for(self, scope: str) -> DataLevel:
        return self.clearances.get(scope, DataLevel.L1)


def _require_aware(value: datetime, field: str = "now") -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")


def validate_org_tree(units: tuple[OrgUnit, ...] | list[OrgUnit]) -> None:
    """Validate uniqueness, parent links, kind order and path consistency."""

    by_id: dict[str, OrgUnit] = {}
    by_path: dict[str, OrgUnit] = {}
    for unit in units:
        if unit.id in by_id:
            raise ValidationError(f"duplicate org unit id: {unit.id}")
        if unit.path in by_path:
            raise ValidationError(f"duplicate org unit path: {unit.path}")
        by_id[unit.id] = unit
        by_path[unit.path] = unit
    for unit in units:
        _assert_no_cycle(unit, by_id)
        if unit.parent_id is not None:
            parent = by_id.get(unit.parent_id)
            if parent is None:
                raise ValidationError(
                    f"org unit {unit.id} references missing parent {unit.parent_id}"
                )
            if unit.kind not in ALLOWED_CHILD_KINDS[parent.kind]:
                raise ValidationError(
                    f"org unit kind {unit.kind.value} is not allowed under "
                    f"{parent.kind.value}"
                )
            expected = f"{parent.path}/{unit.code}"
            if unit.path != expected:
                raise ValidationError(
                    f"org unit {unit.id} path {unit.path!r} does not match "
                    f"parent path {expected!r}"
                )


def _assert_no_cycle(unit: OrgUnit, by_id: dict[str, OrgUnit]) -> None:
    seen = {unit.id}
    current = unit
    while current.parent_id is not None:
        if current.parent_id in seen:
            raise ValidationError(f"cycle detected at org unit {current.parent_id}")
        seen.add(current.parent_id)
        parent = by_id.get(current.parent_id)
        if parent is None:  # pragma: no cover - guarded by caller
            return
        current = parent


@runtime_checkable
class OrgUnitRepo(Protocol):
    async def get(self, unit_id: str) -> OrgUnit | None: ...

    async def by_path(self, path: str) -> OrgUnit | None: ...

    async def children(self, parent_id: str) -> list[OrgUnit]: ...

    async def save(self, unit: OrgUnit) -> None: ...


@runtime_checkable
class MembershipRepo(Protocol):
    async def by_uid(self, uid: str) -> Membership | None: ...

    async def list_by_org(self, org_unit_id: str) -> list[Membership]: ...

    async def save(self, membership: Membership) -> None: ...


@runtime_checkable
class ProjectGrantRepo(Protocol):
    async def active_for(self, uid: str, now: datetime) -> list[ProjectGrant]: ...

    async def save(self, grant: ProjectGrant) -> None: ...

    async def revoke(self, uid: str, project_id: str, actor: str) -> None: ...


@runtime_checkable
class ClearanceRepo(Protocol):
    async def active_for(self, uid: str, now: datetime) -> list[Clearance]: ...