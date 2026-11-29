"""PEP for result distribution (E1-owned thin gate for E4 distributor)."""

from __future__ import annotations

from datetime import datetime

from services.policy.peps import decide_distribution, enforce
from tidal.authz import Decision, PolicyEngine
from tidal.org import DataLevel, PrincipalAttributes


class DistributionPolicyGate:
    def __init__(self, engine: PolicyEngine) -> None:
        self._engine = engine

    async def check(
        self,
        *,
        subject: PrincipalAttributes,
        destination: str | None,
        data_level: DataLevel = DataLevel.L2,
        project: str | None = None,
        owner_bu: str | None = None,
        export_controlled: bool = False,
        zone: str | None = None,
        now: datetime | None = None,
    ) -> Decision:
        return await decide_distribution(
            self._engine,
            subject=subject,
            destination=destination,
            data_level=data_level,
            project=project,
            owner_bu=owner_bu,
            export_controlled=export_controlled,
            zone=zone,
            now=now,
        )

    @staticmethod
    def enforce(decision: Decision) -> Decision:
        return enforce(decision)