"""Kubernetes quantity and timestamp helpers shared by the real load driver."""

from __future__ import annotations

from datetime import datetime


def parse_cpu_quantity(value: str) -> float:
    """Parse a Kubernetes CPU quantity (``"500m"``, ``"2"``) into cores."""

    if value.endswith("m"):
        return float(value[:-1]) / 1000.0
    return float(value)


def parse_memory_quantity_mi(value: str) -> float:
    """Parse a Kubernetes memory quantity into MiB."""

    suffixes = (("Ki", 1 / 1024), ("Mi", 1.0), ("Gi", 1024.0), ("Ti", 1024.0 * 1024))
    for suffix, factor in suffixes:
        if value.endswith(suffix):
            return float(value[: -len(suffix)]) * factor
    return float(value) / (1024.0 * 1024.0)


def parse_timestamp_utc(value: str | None) -> datetime | None:
    """Parse an RFC3339 timestamp (``Z`` suffix) into an aware datetime."""

    if not value:
        return None
    return datetime.fromisoformat(value)


def seconds_between(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None:
        return None
    return (later - earlier).total_seconds()