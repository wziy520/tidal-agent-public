"""Server-side resolution of task ABAC attributes (data level / project).

Submission must never let a caller lower the classification of a task.
The baseline comes from the signed policy bundle (template -> level/project
mapping) and the tenant's governance binding; a caller-provided level may only
*raise* the classification.  Invalid values fail closed instead of silently
falling back to ``L2`` (workflow-security audit P0-4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tidal.errors import ValidationError
from tidal.org import DataLevel

DEFAULT_DATA_LEVEL = DataLevel.L2
DEFAULT_ZONE = None


@dataclass(frozen=True)
class TaskGovernance:
    """Attributes persisted on the task row and consumed by PEP-2/3/egress."""

    org_unit_id: str | None = None
    project_id: str | None = None
    data_level: DataLevel = DEFAULT_DATA_LEVEL
    zone: str | None = DEFAULT_ZONE


def _coerce_level(value: Any) -> DataLevel | None:
    if value is None:
        return None
    if isinstance(value, DataLevel):
        return value
    raw = getattr(value, "value", value)
    try:
        return DataLevel(str(raw).strip().upper())
    except ValueError as exc:
        raise ValidationError(f"data_level must be one of L1..L4, got {raw!r}") from exc


def resolve_data_level(
    requested: Any,
    template_id: str | None,
    policy_data: Any | None,
    *,
    default: DataLevel = DEFAULT_DATA_LEVEL,
) -> DataLevel:
    """Return the highest of default, template policy and requested level.

    A lower caller-provided value never downgrades the server-side baseline.
    """

    levels = [default]
    template_levels = getattr(policy_data, "template_levels", None) or {}
    if template_id is not None:
        template_level = _coerce_level(template_levels.get(template_id))
        if template_level is not None:
            levels.append(template_level)
    requested_level = _coerce_level(requested)
    if requested_level is not None:
        levels.append(requested_level)
    return max(levels, key=lambda level: level.rank)


def resolve_template_project(
    template_id: str | None, policy_data: Any | None
) -> str | None:
    if template_id is None or policy_data is None:
        return None
    projects = getattr(policy_data, "template_projects", None) or {}
    value = projects.get(template_id)
    return str(value) if value else None


def resolve_task_governance(
    *,
    tenant: Any,
    template_id: str | None,
    policy_data: Any | None,
    requested_level: Any = None,
    requested_zone: Any = None,
) -> TaskGovernance:
    """Build the immutable governance snapshot for a submitted task."""

    zone = requested_zone if isinstance(requested_zone, str) and requested_zone else None
    return TaskGovernance(
        org_unit_id=getattr(tenant, "org_unit_id", None),
        project_id=resolve_template_project(template_id, policy_data),
        data_level=resolve_data_level(requested_level, template_id, policy_data),
        zone=zone,
    )


__all__ = [
    "DEFAULT_DATA_LEVEL",
    "TaskGovernance",
    "resolve_data_level",
    "resolve_task_governance",
    "resolve_template_project",
]