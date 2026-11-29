"""Shared scheduler cycle report/state types (kept small for reuse)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from services.scheduler.window_state import WindowPhase

TENANT_PAGE_SIZE = 200
MAX_TENANT_PAGES = 25
LIST_PAGE_SIZE = 200
PER_TENANT_CAP = 50
DEFAULT_MEAN_SERVICE_S = 1800.0
MAX_OVERSAMPLE_FACTOR = 2
MAX_CANDIDATES = 1000


@dataclass(frozen=True)
class CycleReport:
    leader: bool
    leadership_lost: bool
    phase: WindowPhase
    stale: bool
    headroom: float
    batch_size: int
    dispatched: tuple[str, ...] = ()
    expired: tuple[str, ...] = ()
    drained: tuple[str, ...] = ()
    preempted: int = 0
    events: int = 0
    kueue_applied: bool = False
    errors: tuple[str, ...] = ()


@dataclass
class CycleState:
    errors: list[str] = field(default_factory=list)
    dispatched: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    drained: list[str] = field(default_factory=list)
    preempted: int = 0
    events: int = 0
    kueue_applied: bool = False
    leadership_lost: bool = False


class LeadershipLost(Exception):
    pass


def cycle_id() -> str:
    return uuid.uuid4().hex
