"""Capacity fallback and system clock helpers."""

from __future__ import annotations

from datetime import UTC

from services.scheduler.ports import StaticCapacitySource, SystemClock
from tidal.config import TidalSettings


async def test_static_capacity__config_fallback_is_degraded() -> None:
    settings = TidalSettings()
    source = StaticCapacitySource(settings)
    snapshot = await source.snapshot()
    assert snapshot.node_count == settings.agent_node_count
    assert snapshot.agent_cpu_budget == settings.agent_cpu_budget
    assert snapshot.allocatable_cpu == settings.agent_node_count * settings.node_cpu
    assert snapshot.allocatable_mem_gb == settings.agent_node_count * settings.node_mem_gb
    assert settings.node_cpu == 256
    assert settings.node_mem_gb == 2048
    assert settings.node_ssd_gb == 16384
    assert snapshot.source == "config_fallback"
    assert snapshot.degraded is True


async def test_static_capacity__overrides() -> None:
    source = StaticCapacitySource(
        TidalSettings(), node_count=10, cpu_budget=200.0, mem_gb=4096.0
    )
    snapshot = await source.snapshot()
    assert snapshot.node_count == 10
    assert snapshot.allocatable_cpu == 200.0
    assert snapshot.allocatable_mem_gb == 4096.0


def test_system_clock__utc_aware() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == UTC.utcoffset(None)