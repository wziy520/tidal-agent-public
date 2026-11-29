"""Resolve PEP subjects from the organisation directory.

Distributor, vault and runner receive only an owner uid from their callers;
this helper turns it into the attribute set the policy engine needs, falling
back to a minimal subject when no directory is configured (never to "allow").
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from tidal.org import Clearance, Membership, OrgUnit, PrincipalAttributes, ProjectGrant
from tidal.principal import build_principal


class OrgDirectoryLike(Protocol):
    async def by_uid(self, uid: str) -> Membership | None: ...

    async def get(self, unit_id: str) -> OrgUnit | None: ...

    async def active_grants(self, uid: str, now: datetime) -> list[ProjectGrant]: ...

    async def active_clearances(
        self, uid: str, now: datetime
    ) -> list[Clearance]: ...


async def resolve_subject(
    uid: str,
    *,
    directory: Any | None,
    now: datetime,
    role: str | None = None,
) -> PrincipalAttributes:
    if directory is None:
        return build_principal(uid=uid, now=now, role=role)
    membership = await directory.by_uid(uid)
    org_unit = (
        await directory.get(membership.org_unit_id) if membership is not None else None
    )
    grants = await directory.active_grants(uid, now)
    clearances = await directory.active_clearances(uid, now)
    return build_principal(
        uid=uid,
        now=now,
        role=role,
        org_unit=org_unit,
        membership=membership,
        grants=grants,
        clearances=clearances,
    )


__all__ = ["OrgDirectoryLike", "resolve_subject"]