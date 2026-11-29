"""PEP-3 gate for MCP tool calls and credential use (E1-owned, thin).

The gateway calls this before proxying; a deny means the credential is never
injected and the upstream tool is never invoked.
"""

from __future__ import annotations

from datetime import datetime

from services.policy.peps import (
    decide_credential_use,
    decide_tool_call,
    enforce,
)
from tidal.authz import Decision, PolicyEngine
from tidal.org import DataLevel, PrincipalAttributes


class ToolPolicyGate:
    def __init__(self, engine: PolicyEngine) -> None:
        self._engine = engine

    async def check_tool(
        self,
        *,
        subject: PrincipalAttributes,
        tool: str,
        write: bool = False,
        project: str | None = None,
        owner_bu: str | None = None,
        data_level: DataLevel = DataLevel.L2,
        zone: str | None = None,
        need_to_know: bool = False,
        ip_zone: str | None = None,
        now: datetime | None = None,
    ) -> Decision:
        return await decide_tool_call(
            self._engine,
            subject=subject,
            tool=tool,
            write=write,
            project=project,
            owner_bu=owner_bu,
            data_level=data_level,
            zone=zone,
            need_to_know=need_to_know,
            ip_zone=ip_zone,
            now=now,
        )

    async def check_credential(
        self,
        *,
        subject: PrincipalAttributes,
        tool: str,
        credential_project: str | None = None,
        owner_bu: str | None = None,
        data_level: DataLevel = DataLevel.L2,
        zone: str | None = None,
        need_to_know: bool = False,
        ip_zone: str | None = None,
        now: datetime | None = None,
    ) -> Decision:
        return await decide_credential_use(
            self._engine,
            subject=subject,
            tool=tool,
            credential_project=credential_project,
            owner_bu=owner_bu,
            data_level=data_level,
            zone=zone,
            need_to_know=need_to_know,
            ip_zone=ip_zone,
            now=now,
        )

    @staticmethod
    def enforce(decision: Decision) -> Decision:
        return enforce(decision)