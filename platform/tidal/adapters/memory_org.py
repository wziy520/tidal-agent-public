"""In-memory organisation directory (dev/test adapter for E1 repos)."""

from __future__ import annotations

import asyncio
from datetime import datetime

from tidal.org import Clearance, Membership, OrgUnit, ProjectGrant
from tidal.quota_tree import OrgQuota


class MemoryOrgDirectory:
    """Combined org store; distinct method names for grants vs clearances."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._units: dict[str, OrgUnit] = {}
        self._memberships: dict[str, Membership] = {}
        self._grants: dict[tuple[str, str], ProjectGrant] = {}
        self._clearances: dict[tuple[str, str], Clearance] = {}
        self._quotas: dict[str, OrgQuota] = {}

    # --- OrgUnitRepo -------------------------------------------------------
    async def get(self, unit_id: str) -> OrgUnit | None:
        async with self._lock:
            return self._units.get(unit_id)

    async def by_path(self, path: str) -> OrgUnit | None:
        async with self._lock:
            return next(
                (unit for unit in self._units.values() if unit.path == path), None
            )

    async def children(self, parent_id: str) -> list[OrgUnit]:
        async with self._lock:
            rows = [
                unit for unit in self._units.values() if unit.parent_id == parent_id
            ]
        rows.sort(key=lambda unit: unit.path)
        return rows

    async def save(self, unit: OrgUnit) -> None:
        async with self._lock:
            self._units[unit.id] = unit

    async def list_units(self) -> list[OrgUnit]:
        async with self._lock:
            rows = list(self._units.values())
        rows.sort(key=lambda unit: unit.path)
        return rows

    # --- MembershipRepo ----------------------------------------------------
    async def by_uid(self, uid: str) -> Membership | None:
        async with self._lock:
            return self._memberships.get(uid)

    async def list_by_org(self, org_unit_id: str) -> list[Membership]:
        async with self._lock:
            return [
                membership
                for membership in self._memberships.values()
                if membership.org_unit_id == org_unit_id
            ]

    async def save_membership(self, membership: Membership) -> None:
        async with self._lock:
            self._memberships[membership.uid] = membership

    async def list_memberships(self) -> list[Membership]:
        async with self._lock:
            return list(self._memberships.values())

    # --- ProjectGrantRepo --------------------------------------------------
    async def active_grants(self, uid: str, now: datetime) -> list[ProjectGrant]:
        async with self._lock:
            rows = [
                grant
                for (owner, _), grant in self._grants.items()
                if owner == uid and grant.is_active(now)
            ]
        rows.sort(key=lambda grant: grant.project_id)
        return rows

    async def list_grants(self, uid: str) -> list[ProjectGrant]:
        async with self._lock:
            rows = [
                grant
                for (owner, _), grant in self._grants.items()
                if owner == uid
            ]
        rows.sort(key=lambda grant: grant.project_id)
        return rows

    async def save_grant(self, grant: ProjectGrant) -> None:
        async with self._lock:
            self._grants[(grant.uid, grant.project_id)] = grant

    async def revoke_grants(
        self, uid: str, keep_projects: frozenset[str], actor: str
    ) -> int:
        async with self._lock:
            stale = [
                key
                for key in self._grants
                if key[0] == uid and key[1] not in keep_projects
            ]
            for key in stale:
                del self._grants[key]
            return len(stale)

    async def revoke(self, uid: str, project_id: str, actor: str) -> None:
        async with self._lock:
            self._grants.pop((uid, project_id), None)

    # --- ClearanceRepo -----------------------------------------------------
    async def active_clearances(
        self, uid: str, now: datetime
    ) -> list[Clearance]:
        async with self._lock:
            rows = [
                clearance
                for (owner, _), clearance in self._clearances.items()
                if owner == uid and clearance.is_active(now)
            ]
        rows.sort(key=lambda clearance: (clearance.scope, clearance.level.value))
        return rows

    async def list_clearances(self, uid: str) -> list[Clearance]:
        async with self._lock:
            rows = [
                clearance
                for (owner, _), clearance in self._clearances.items()
                if owner == uid
            ]
        rows.sort(key=lambda clearance: (clearance.scope, clearance.level.value))
        return rows

    async def save_clearance(self, clearance: Clearance) -> None:
        async with self._lock:
            self._clearances[(clearance.uid, clearance.scope)] = clearance

    # --- quota tree (parity with PgOrgDirectory) --------------------------
    async def save_quota(self, quota: OrgQuota) -> None:
        async with self._lock:
            self._quotas[quota.org_unit_id] = quota

    async def list_quotas(self) -> list[OrgQuota]:
        async with self._lock:
            rows = list(self._quotas.values())
        rows.sort(key=lambda quota: quota.org_unit_id)
        return rows

    async def get_quota(self, org_unit_id: str) -> OrgQuota | None:
        async with self._lock:
            return self._quotas.get(org_unit_id)

    # --- lifecycle convenience --------------------------------------------
    async def revoke_prefix_memberships(self, uid: str) -> None:
        async with self._lock:
            self._memberships.pop(uid, None)
            for key in [key for key in self._grants if key[0] == uid]:
                del self._grants[key]
            for key in [key for key in self._clearances if key[0] == uid]:
                del self._clearances[key]