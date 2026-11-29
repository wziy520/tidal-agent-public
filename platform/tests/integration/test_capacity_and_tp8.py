"""Configurable capacity source and the TP8 pool gate switch."""

from __future__ import annotations

import pytest

from services.wiring.capacity import GatewayNodeProbe, SettingsCapacitySource
from services.wiring.memory_stack import (
    build_memory_stack,
    healthy_values,
    make_memory_settings,
)
from tests.e2e.conftest import client_for, login, submit_queued


class _Probe:
    def __init__(self, nodes: int = 7, *, fail: bool = False) -> None:
        self.nodes = nodes
        self.fail = fail
        self.selectors: list[str] = []

    async def count_nodes(self, label_selector: str) -> int:
        self.selectors.append(label_selector)
        if self.fail:
            raise RuntimeError("kube api unavailable")
        return self.nodes


async def test_config_capacity_source_is_degraded_fallback() -> None:
    settings = make_memory_settings(capacity_tp8_node_count=12)
    snapshot = await SettingsCapacitySource(settings).snapshot()
    assert snapshot.degraded is True
    assert snapshot.node_count == settings.agent_node_count
    assert snapshot.tp8_node_count == 12


async def test_kubernetes_probe_overrides_node_count() -> None:
    settings = make_memory_settings(
        capacity_source="kubernetes", capacity_tp8_node_count=2
    )
    probe = _Probe(nodes=7)
    snapshot = await SettingsCapacitySource(settings, probe=probe).snapshot()
    assert snapshot.source == "kubernetes"
    assert snapshot.node_count == 7
    assert snapshot.tp8_node_count == 2
    assert probe.selectors == ["tidal.io/agent-allowed=true"]


async def test_gateway_node_probe_delegates() -> None:
    probe = GatewayNodeProbe(_Probe(nodes=4))
    assert await probe.count_nodes("tidal.io/agent-allowed=true") == 4


async def test_kubernetes_probe_failure_falls_back() -> None:
    settings = make_memory_settings(capacity_source="kubernetes")
    snapshot = await SettingsCapacitySource(
        settings, probe=_Probe(fail=True)
    ).snapshot()
    assert snapshot.degraded is True
    assert snapshot.node_count == settings.agent_node_count


def _headroom_values(ttft: float) -> dict[str, float]:
    values = healthy_values()
    values["ttft_p99_s"] = ttft  # margin = 1 - ttft/5 (D-019 redline)
    return values


async def _submit_and_cycle(settings, values, *, cycles: int = 2):
    stack = build_memory_stack(
        settings=settings, watchdog_values=values
    )
    async with client_for(stack.apiserver) as api:
        token, _tenant = await login(api)
        task_id = await submit_queued(api, token)
        report = None
        for _ in range(cycles):
            await stack.run_watchdog()
            report = await stack.run_scheduler()
        return stack, task_id, report


async def test_tp8_gate_blocks_between_default_and_tp8_thresholds() -> None:
    settings = make_memory_settings(tp8_gate_enabled=True)
    stack, task_id, report = await _submit_and_cycle(
        settings, _headroom_values(3.5)
    )
    assert report.headroom == pytest.approx(0.30)
    assert stack.launcher.launch_count(task_id) == 0
    assert task_id not in report.dispatched


async def test_tp8_gate_admits_above_tp8_threshold() -> None:
    settings = make_memory_settings(tp8_gate_enabled=True)
    stack, task_id, report = await _submit_and_cycle(
        settings, _headroom_values(2.5)
    )
    assert report.headroom == pytest.approx(0.5)
    assert task_id in report.dispatched


async def test_default_gate_still_admits_at_default_threshold() -> None:
    settings = make_memory_settings()
    stack, task_id, report = await _submit_and_cycle(
        settings, _headroom_values(2.5)
    )
    assert report.headroom == pytest.approx(0.5)
    assert task_id in report.dispatched