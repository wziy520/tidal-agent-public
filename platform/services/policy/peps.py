"""The four E1 decision points (PEP helpers) shared by E2/E3/E4.

Each helper builds a complete :class:`DecisionRequest` and calls the stable
``PolicyClient.decide`` signature.  ``enforce`` converts a deny into the
typed ``PolicyDeniedError`` used by API/gateway boundaries.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from tidal.authz import (
    ActionAttributes,
    ContextAttributes,
    Decision,
    DecisionRequest,
    Operations,
    PolicyDeniedError,
    PolicyEngine,
    ResourceAttributes,
)
from tidal.org import DataLevel, PrincipalAttributes


async def decide_admission(
    engine: PolicyEngine,
    *,
    subject: PrincipalAttributes,
    task_type: str,
    data_level: DataLevel = DataLevel.L2,
    project: str | None = None,
    owner_bu: str | None = None,
    need_to_know: bool = False,
    export_controlled: bool = False,
    zone: str | None = None,
    template_id: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """PEP-1: may this subject submit this task/data class?"""

    return await _decide(
        engine,
        operation=Operations.TASK_SUBMIT,
        subject=subject,
        resource=ResourceAttributes(
            kind="task",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
            export_controlled=export_controlled,
            need_to_know=need_to_know,
            template_id=template_id,
        ),
        action=ActionAttributes(operation=Operations.TASK_SUBMIT, task_type=task_type),
        now=now,
    )


async def decide_scheduling(
    engine: PolicyEngine,
    *,
    subject: PrincipalAttributes,
    task_type: str,
    data_level: DataLevel = DataLevel.L2,
    project: str | None = None,
    owner_bu: str | None = None,
    zone: str | None = None,
    window_open: bool = True,
    headroom: float = 1.0,
    ip_zone: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """PEP-2: placement / runtime class / egress profile."""

    return await _decide(
        engine,
        operation=Operations.TASK_SCHEDULE,
        subject=subject,
        resource=ResourceAttributes(
            kind="task",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
        ),
        action=ActionAttributes(operation=Operations.TASK_SCHEDULE, task_type=task_type),
        now=now,
        window_open=window_open,
        headroom=headroom,
        ip_zone=ip_zone,
    )


async def decide_distribution(
    engine: PolicyEngine,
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
    """PEP-D: may task output be distributed to this destination?"""

    return await _decide(
        engine,
        operation=Operations.DISTRIBUTION_DISPATCH,
        subject=subject,
        resource=ResourceAttributes(
            kind="distribution",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
            export_controlled=export_controlled,
        ),
        action=ActionAttributes(
            operation=Operations.DISTRIBUTION_DISPATCH, destination=destination
        ),
        now=now,
    )


async def decide_credential_use(
    engine: PolicyEngine,
    *,
    subject: PrincipalAttributes,
    tool: str | None = None,
    credential_project: str | None = None,
    owner_bu: str | None = None,
    data_level: DataLevel = DataLevel.L2,
    export_controlled: bool = False,
    zone: str | None = None,
    need_to_know: bool = False,
    ip_zone: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """PEP-3: may the task use this credential/tool right now?"""

    return await _decide(
        engine,
        operation=Operations.CREDENTIAL_USE,
        subject=subject,
        resource=ResourceAttributes(
            kind="credential",
            owner_bu=owner_bu,
            project=credential_project,
            data_level=data_level,
            zone=zone,
            export_controlled=export_controlled,
            need_to_know=need_to_know,
        ),
        action=ActionAttributes(operation=Operations.CREDENTIAL_USE, tool=tool),
        now=now,
        ip_zone=ip_zone,
    )


async def decide_tool_call(
    engine: PolicyEngine,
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
    return await _decide(
        engine,
        operation=Operations.TOOL_CALL,
        subject=subject,
        resource=ResourceAttributes(
            kind="tool",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
            need_to_know=need_to_know,
        ),
        action=ActionAttributes(operation=Operations.TOOL_CALL, tool=tool, write=write),
        now=now,
        ip_zone=ip_zone,
    )


async def decide_data_read(
    engine: PolicyEngine,
    *,
    subject: PrincipalAttributes,
    data_level: DataLevel = DataLevel.L2,
    project: str | None = None,
    owner_bu: str | None = None,
    need_to_know: bool = False,
    export_controlled: bool = False,
    zone: str | None = None,
    ip_zone: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """PEP-4: result-level row filtering / column masking."""

    return await _decide(
        engine,
        operation=Operations.DATA_READ,
        subject=subject,
        resource=ResourceAttributes(
            kind="data",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
            export_controlled=export_controlled,
            need_to_know=need_to_know,
        ),
        action=ActionAttributes(operation=Operations.DATA_READ, write=False),
        now=now,
        ip_zone=ip_zone,
    )


async def decide_egress(
    engine: PolicyEngine,
    *,
    subject: PrincipalAttributes,
    destination: str | None,
    data_level: DataLevel = DataLevel.L2,
    project: str | None = None,
    owner_bu: str | None = None,
    export_controlled: bool = False,
    zone: str | None = None,
    ip_zone: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """PEP-4/E2: egress gateway decides whether a connection is allowed."""

    return await _decide(
        engine,
        operation=Operations.EGRESS_CONNECT,
        subject=subject,
        resource=ResourceAttributes(
            kind="data",
            owner_bu=owner_bu,
            project=project,
            data_level=data_level,
            zone=zone,
            export_controlled=export_controlled,
        ),
        action=ActionAttributes(
            operation=Operations.EGRESS_CONNECT, destination=destination
        ),
        now=now,
        ip_zone=ip_zone,
    )


def enforce(decision: Decision) -> Decision:
    """Raise ``PolicyDeniedError`` if the decision is a deny."""

    if not decision.allowed:
        raise PolicyDeniedError(decision)
    return decision


async def _decide(
    engine: PolicyEngine,
    *,
    operation: str,
    subject: PrincipalAttributes,
    resource: ResourceAttributes,
    action: ActionAttributes,
    now: datetime | None = None,
    window_open: bool = True,
    headroom: float = 1.0,
    ip_zone: str | None = None,
) -> Decision:
    request = DecisionRequest(
        request_id=uuid.uuid4().hex,
        operation=operation,
        subject=subject,
        resource=resource,
        action=action,
        context=ContextAttributes(
            window_open=window_open,
            headroom=headroom,
            ip_zone=ip_zone,
            request_ts=now or datetime.now(UTC),
        ),
    )
    return await engine.decide(request)