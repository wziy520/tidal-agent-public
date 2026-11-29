"""TidalAgent domain core.

Pure, clock-injected domain logic plus storage/runtime ports.  Concrete
adapters live in ``tidal.adapters``; services depend only on ``tidal.ports``.
"""

from __future__ import annotations

from tidal.calendar import DayKind, Override, TidalCalendar
from tidal.config import Settings, TidalSettings
from tidal.errors import (
    AuthError,
    Conflict,
    ForbiddenError,
    InvalidTransition,
    NotFound,
    PreemptedError,
    QuotaExceeded,
    TidalError,
    UpstreamError,
    ValidationError,
    WindowClosed,
)
from tidal.fairshare import aging_boost, drf_allocate, edf_sort
from tidal.headroom import Hysteresis, compute_headroom, normalize_margin
from tidal.models import (
    AuditEntry,
    HeadroomSnapshot,
    QueueEntry,
    ResourceUsage,
    Task,
    TaskEvent,
    TaskType,
    Tenant,
    TenantQuota,
    UsageRecord,
)
from tidal.statemachine import (
    TERMINAL,
    TRANSITIONS,
    TaskState,
    validate_transition,
)

__all__ = [
    "TERMINAL",
    "TRANSITIONS",
    "AuditEntry",
    "AuthError",
    "Conflict",
    "DayKind",
    "ForbiddenError",
    "HeadroomSnapshot",
    "Hysteresis",
    "InvalidTransition",
    "NotFound",
    "Override",
    "PreemptedError",
    "QueueEntry",
    "QuotaExceeded",
    "ResourceUsage",
    "Settings",
    "Task",
    "TaskEvent",
    "TaskState",
    "TaskType",
    "Tenant",
    "TenantQuota",
    "TidalCalendar",
    "TidalError",
    "TidalSettings",
    "UpstreamError",
    "UsageRecord",
    "ValidationError",
    "WindowClosed",
    "aging_boost",
    "compute_headroom",
    "drf_allocate",
    "edf_sort",
    "normalize_margin",
    "validate_transition",
]