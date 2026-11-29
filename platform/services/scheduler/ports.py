"""Service-local ports and extensions used by the scheduler.

The domain core owns the persisted models and repository protocols.  Services
additionally need capacity snapshots, gate/window state storage, CAS task
stores and queue adapters able to close a claimed row after dispatch.  These
protocols are intentionally minimal so tests can provide deterministic fakes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from services.scheduler.window_state import WindowPhase, WindowState
from tidal.config import TidalSettings
from tidal.models import HeadroomSnapshot, QueueEntry, Task, TaskEvent, Tenant
from tidal.ports import EventSink, TenantRepo
from tidal.statemachine import TaskState


@dataclass(frozen=True)
class GateState:
    """watchdog gate snapshot plus scheduler-facing metadata."""

    snapshot: HeadroomSnapshot
    phase: WindowPhase
    stale_signals: tuple[str, ...] = ()
    emergency: bool = False


@dataclass(frozen=True)
class CapacitySnapshot:
    """Node pool capacity used for admission quota computation."""

    node_count: int
    allocatable_cpu: float
    allocatable_mem_gb: float
    agent_cpu_budget: float
    tp8_node_count: int = 0
    source: str = "kubernetes"

    @property
    def degraded(self) -> bool:
        return self.source == "config_fallback"


@runtime_checkable
class ClusterCapacitySource(Protocol):
    async def snapshot(self) -> CapacitySnapshot: ...


class StaticCapacitySource:
    """Config fallback used when the K8s capacity source is unavailable.

    ``/readyz`` must mark the service degraded while this source is active
    (``CapacitySnapshot.degraded``).
    """

    def __init__(
        self,
        settings: TidalSettings,
        *,
        node_count: int | None = None,
        cpu_budget: float | None = None,
        mem_gb: float | None = None,
    ) -> None:
        nodes = settings.agent_node_count if node_count is None else node_count
        cpu = settings.agent_cpu_budget if cpu_budget is None else cpu_budget
        # D-018: allocatable capacity follows the real node shape unless an
        # explicit override is supplied; the policy budget remains separate.
        allocatable_cpu = (
            max(0, nodes) * settings.node_cpu if cpu_budget is None else cpu_budget
        )
        allocatable_mem = (
            max(0, nodes) * settings.node_mem_gb if mem_gb is None else mem_gb
        )
        self._snapshot = CapacitySnapshot(
            node_count=max(0, nodes),
            allocatable_cpu=max(0.0, float(allocatable_cpu)),
            allocatable_mem_gb=max(0.0, float(allocatable_mem)),
            agent_cpu_budget=max(0.0, cpu),
            source="config_fallback",
        )

    async def snapshot(self) -> CapacitySnapshot:
        return self._snapshot


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True)
class SchedulerRepos:
    """Repository bundle injected into the scheduler loop."""

    tasks: SchedulerTaskStore
    queue: DispatchQueueStore
    tenants: TenantRepo
    event_sink: EventSink


@runtime_checkable
class SchedulerTaskStore(Protocol):
    async def get(self, task_id: str) -> Task | None: ...

    async def save(self, task: Task) -> None: ...

    async def cas_transition(
        self,
        task_id: str,
        expected: TaskState,
        to: TaskState,
        now: datetime,
        *,
        reason: str = "",
        actor: str = "system:scheduler",
        lease_owner: str | None = None,
    ) -> tuple[Task, TaskEvent] | None:
        """Transition only if the stored state still equals ``expected``.

        ``lease_owner`` carries the leader fence token; a write from a stale
        leader whose lease was superseded must be rejected.
        """
        ...

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
    ) -> tuple[list[Task], int]: ...

    async def count_running(self, tenant_id: str) -> int: ...

    async def count_active(self, tenant_id: str) -> int:
        """RUNNING + ADMITTED tasks used for concurrency quota checks."""
        ...

    async def list_expired(self, now: datetime, limit: int) -> list[Task]:
        """QUEUED tasks with ``deadline < now`` via a predicate query."""
        ...


@runtime_checkable
class DispatchQueueStore(Protocol):
    async def enqueue(self, entry: QueueEntry) -> None: ...

    async def dequeue_batch(
        self,
        limit: int,
        exclude_tenants: frozenset[str],
        *,
        lease_owner: str | None = None,
    ) -> list[QueueEntry]: ...

    async def requeue(
        self, entry: QueueEntry, *, lease_owner: str | None = None
    ) -> None: ...

    async def requeue_task(
        self,
        task_id: str,
        *,
        run_after: datetime | None = None,
        lease_owner: str | None = None,
    ) -> bool:
        """Reopen a claimed/admitted entry, optionally delaying its run time."""
        ...

    async def complete(
        self, task_id: str, *, lease_owner: str | None = None
    ) -> None:
        """Close a queue row after a successful dispatch."""
        ...

    async def position(self, task_id: str) -> int: ...

    async def depth(self) -> dict[str, int]: ...

    async def reclaim_expired(self) -> int:
        """Return CLAIMED rows whose lease expired to QUEUED."""
        ...


@runtime_checkable
class GateStateStore(Protocol):
    async def read(self) -> GateState | None: ...

    async def write(
        self,
        snapshot: HeadroomSnapshot,
        phase: WindowPhase,
        *,
        stale_signals: tuple[str, ...] = (),
        emergency: bool = False,
    ) -> None: ...

    async def read_window_state(self) -> WindowState | None: ...

    async def write_window_state(self, state: WindowState) -> None: ...


@runtime_checkable
class LeaderElector(Protocol):
    @property
    def is_leader(self) -> bool: ...

    @property
    def fence(self) -> int: ...

    async def try_acquire(self) -> bool: ...

    async def renew(self) -> bool: ...

    async def confirm(self) -> bool: ...

    async def release(self) -> None: ...


@runtime_checkable
class TenantDirectory(Protocol):
    async def get(self, tenant_id: str) -> Tenant | None: ...

    async def list(self, page: int, limit: int) -> tuple[list[Tenant], int]: ...