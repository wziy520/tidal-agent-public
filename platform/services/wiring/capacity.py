"""Configurable cluster-capacity source for the scheduler.

Spec 01 §1.9 requires ``ClusterCapacitySource`` to prefer live Kubernetes
allocatable data and fall back to configuration with a degraded signal.  The
memory stack and local development use the configuration path; a deployment
can inject a Kubernetes probe without touching the scheduler loop.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from services.scheduler.ports import CapacitySnapshot, StaticCapacitySource
from tidal.config import TidalSettings

NODE_LABEL_SELECTOR = "tidal.io/agent-allowed=true"


@runtime_checkable
class NodeProbe(Protocol):
    async def count_nodes(self, label_selector: str) -> int: ...


class GatewayNodeProbe:
    """Adapt the runner's Kubernetes gateway to the capacity probe protocol."""

    def __init__(self, gateway: NodeProbe) -> None:
        self._gateway = gateway

    async def count_nodes(self, label_selector: str) -> int:
        return await self._gateway.count_nodes(label_selector)


class SettingsCapacitySource:
    """Read capacity from ``TidalSettings`` with an optional K8s node probe.

    ``TIDAL_CAPACITY_SOURCE=kubernetes`` enables the probe; any probe failure
    falls back to the configured node count and marks the snapshot degraded, so
    ``/readyz`` can surface the loss of live capacity data.
    """

    def __init__(
        self,
        settings: TidalSettings,
        *,
        probe: NodeProbe | None = None,
        node_selector: str = NODE_LABEL_SELECTOR,
    ) -> None:
        self._settings = settings
        self._probe = probe
        self._node_selector = node_selector
        self._fallback = StaticCapacitySource(settings)

    async def snapshot(self) -> CapacitySnapshot:
        fallback = await self._fallback.snapshot()
        if self._settings.capacity_source != "kubernetes" or self._probe is None:
            return _with_tp8(fallback, self._settings.capacity_tp8_node_count)
        try:
            nodes = await self._probe.count_nodes(self._node_selector)
        except Exception:  # noqa: BLE001 - degraded fallback is the contract
            return _with_tp8(fallback, self._settings.capacity_tp8_node_count)
        if nodes <= 0:
            return _with_tp8(fallback, self._settings.capacity_tp8_node_count)
        return CapacitySnapshot(
            node_count=nodes,
            allocatable_cpu=fallback.allocatable_cpu,
            allocatable_mem_gb=fallback.allocatable_mem_gb,
            agent_cpu_budget=fallback.agent_cpu_budget,
            tp8_node_count=self._settings.capacity_tp8_node_count,
            source="kubernetes",
        )


def _with_tp8(snapshot: CapacitySnapshot, tp8_nodes: int) -> CapacitySnapshot:
    return CapacitySnapshot(
        node_count=snapshot.node_count,
        allocatable_cpu=snapshot.allocatable_cpu,
        allocatable_mem_gb=snapshot.allocatable_mem_gb,
        agent_cpu_budget=snapshot.agent_cpu_budget,
        tp8_node_count=max(0, tp8_nodes),
        source=snapshot.source,
    )