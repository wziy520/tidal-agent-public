"""Minimal in-process Prometheus metrics (health server /metrics)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

_COUNTER_HELP = {
    "runtime_handler_duration_seconds": "Handler execution time",
    "runtime_checkpoint_total": "Checkpoint writes by outcome",
    "runtime_heartbeat_failures_total": "Heartbeat send failures",
    "runtime_drain_total": "Drain signals observed at step boundaries",
    "runtime_llm_requests_total": "LLM gateway requests by model/status",
    "runtime_handler_total": "Handler executions by status",
    "runtime_workflow_total": "Workflow DAG executions by status",
    "runtime_workflow_duration_seconds": "Workflow DAG execution time",
}
_HISTOGRAMS = frozenset(
    {"runtime_handler_duration_seconds", "runtime_workflow_duration_seconds"}
)
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_HIST_SUMS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_HIST_COUNTS: dict[tuple[str, tuple[tuple[str, str], ...]], int] = defaultdict(int)


def _label_key(labels: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(key), str(value)) for key, value in labels.items()))


def inc(name: str, amount: float = 1.0, **labels: Any) -> None:
    _COUNTERS[(name, _label_key(labels))] += amount


def observe(name: str, value: float, **labels: Any) -> None:
    key = (name, _label_key(labels))
    _HIST_SUMS[key] += value
    _HIST_COUNTS[key] += 1


def _fmt_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    body = ",".join(f'{key}="{value}"' for key, value in labels)
    return "{" + body + "}"


def render() -> str:
    lines: list[str] = []
    for name, help_text in _COUNTER_HELP.items():
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} counter")
        families = {
            key: value for key, value in _COUNTERS.items() if key[0] == name
        }
        if not families:
            lines.append(f"{name} 0")
        for (_name, labels), value in sorted(families.items()):
            lines.append(f"{name}{_fmt_labels(labels)} {value:g}")
        if name in _HISTOGRAMS:
            for (_name, labels), total in sorted(_HIST_SUMS.items()):
                if _name != name:
                    continue
                count = _HIST_COUNTS[(_name, labels)]
                lines.append(f"{name}_sum{_fmt_labels(labels)} {total:g}")
                lines.append(f"{name}_count{_fmt_labels(labels)} {count}")
    return "\n".join(lines) + "\n"


def reset() -> None:
    _COUNTERS.clear()
    _HIST_SUMS.clear()
    _HIST_COUNTS.clear()