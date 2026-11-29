"""Pure deterministic arrival/attribute generator (T-LOAD-01).

Arrival process: 5-minute linear ramp to ``rate_per_s``, steady segment, then a
``burst_rate_per_s`` burst and an exponential tail used to fill the requested
task count.  ``initial_backlog`` tasks are placed at t=0 (QUEUED) so a soak can
hold 10k queued while 1k run.  Ramp arrivals use thinning on a Poisson process;
all randomness comes from ``random.Random(seed)`` so plans are reproducible.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from loadgen.model import ArrivalPlan, LoadProfile, LoadTask

TENANT_PREFIX = "tenant-"
DURATION_FLOOR_S = 30.0
MAX_SCHEDULE_S = 7 * 24 * 3600.0
BURST_WINDOW_S = 60.0


def zipf_weights(count: int, exponent: float) -> tuple[float, ...]:
    """Normalized Zipf weights, descending (head tenants first)."""

    if count <= 0:
        raise ValueError("count must be > 0")
    if exponent <= 0:
        raise ValueError("exponent must be > 0")
    raw = [1.0 / (rank**exponent) for rank in range(1, count + 1)]
    total = sum(raw)
    return tuple(value / total for value in raw)


def tenant_weights(count: int, exponent: float = 1.1) -> tuple[tuple[str, float], ...]:
    """``(tenant_id, weight)`` pairs sorted by descending weight."""

    return tuple(
        (f"{TENANT_PREFIX}{index:04d}", weight)
        for index, weight in enumerate(zipf_weights(count, exponent))
    )


def _ramp_arrivals(rng: random.Random, rate: float, ramp_s: float) -> list[float]:
    if ramp_s <= 0 or rate <= 0:
        return []
    arrivals: list[float] = []
    now = 0.0
    while True:
        now += rng.expovariate(rate)
        if now >= ramp_s:
            return arrivals
        acceptance = now / ramp_s
        if rng.random() <= acceptance:
            arrivals.append(now)


def _poisson_segment(
    rng: random.Random, start: float, duration: float, rate: float, limit: int
) -> list[float]:
    arrivals: list[float] = []
    now = start
    end = start + duration
    while len(arrivals) < limit:
        now += rng.expovariate(rate)
        if now >= end:
            return arrivals
        arrivals.append(now)
    return arrivals


def _schedule_arrivals(profile: LoadProfile, count: int) -> list[float]:
    """Monotonic arrival offsets for ``count`` non-preloaded tasks."""

    rng = random.Random(profile.seed * 7919 + 1)
    arrivals: list[float] = []
    ramp_end = profile.ramp_s
    arrivals.extend(_ramp_arrivals(rng, profile.rate_per_s, profile.ramp_s)[:count])
    if len(arrivals) >= count:
        return arrivals[:count]

    steady = _poisson_segment(
        rng,
        ramp_end,
        profile.steady_s,
        profile.rate_per_s,
        count - len(arrivals),
    )
    arrivals.extend(steady)
    if len(arrivals) >= count:
        return arrivals[:count]

    burst = _poisson_segment(
        rng,
        ramp_end + profile.steady_s,
        profile.burst_s,
        profile.burst_rate_per_s,
        count - len(arrivals),
    )
    arrivals.extend(burst)
    if len(arrivals) >= count:
        return arrivals[:count]

    tail_start = ramp_end + profile.steady_s + profile.burst_s
    tail = _poisson_segment(
        rng,
        tail_start,
        MAX_SCHEDULE_S,
        profile.rate_per_s,
        count - len(arrivals),
    )
    arrivals.extend(tail)
    if len(arrivals) < count:  # pragma: no cover - only with pathological rates
        raise ValueError("arrival schedule exhausted before reaching task count")
    return arrivals[:count]


def _sliding_peak_per_s(offsets: list[float], window_s: float = BURST_WINDOW_S) -> float:
    if not offsets:
        return 0.0
    ordered = sorted(offsets)
    left = 0
    peak = 0
    for right, value in enumerate(ordered):
        while value - ordered[left] > window_s:
            left += 1
        peak = max(peak, right - left + 1)
    return peak / window_s


def _sample_attributes(
    profile: LoadProfile, count: int, preloaded: int
) -> tuple[list[dict[str, Any]], tuple[tuple[str, float], ...]]:
    rng = random.Random(profile.seed * 104729 + 2)
    distribution = tenant_weights(profile.tenants, profile.zipf_s)
    tenant_ids = [tenant for tenant, _ in distribution]
    tenant_weights_list = [weight for _, weight in distribution]
    task_types = [item[0] for item in profile.task_type_weights]
    task_type_weights = [item[1] for item in profile.task_type_weights]
    resources = [(item[0], item[1]) for item in profile.resource_mix]
    resource_weights = [item[2] for item in profile.resource_mix]
    mu = math.log(profile.duration_median_s)
    samples: list[dict[str, Any]] = []
    for index in range(count):
        cpu, mem = rng.choices(resources, weights=resource_weights, k=1)[0]
        duration = rng.lognormvariate(mu, profile.duration_sigma)
        deadline = None
        if rng.random() < profile.deadline_ratio:
            deadline = rng.uniform(1.5, 4.0)  # multiplier of duration
        samples.append(
            {
                "id": hashlib.sha256(
                    f"{profile.seed}:{index}".encode()
                ).hexdigest()[:32],
                "index": index,
                "tenant_id": rng.choices(
                    tenant_ids, weights=tenant_weights_list, k=1
                )[0],
                "task_type": rng.choices(
                    task_types, weights=task_type_weights, k=1
                )[0],
                "est_cpu": cpu,
                "est_mem_gb": mem,
                "duration_s": max(DURATION_FLOOR_S, duration),
                "deadline_multiplier": deadline,
                "priority": rng.randint(0, 100),
                "preloaded": index < preloaded,
            }
        )
    return samples, distribution


def build_arrival_plan(profile: LoadProfile) -> ArrivalPlan:
    """Build the deterministic plan; identical profiles produce equal digests."""

    scheduled_count = profile.tasks - profile.initial_backlog
    offsets = _schedule_arrivals(profile, scheduled_count)
    samples, distribution = _sample_attributes(
        profile, profile.tasks, profile.initial_backlog
    )

    tasks: list[LoadTask] = []
    offset_cursor = 0
    for sample in samples:
        if sample["preloaded"]:
            arrival = 0.0
        else:
            arrival = offsets[offset_cursor]
            offset_cursor += 1
        deadline = None
        if sample["deadline_multiplier"] is not None:
            deadline = arrival + sample["duration_s"] * sample["deadline_multiplier"]
        tasks.append(
            LoadTask(
                id=sample["id"],
                index=sample["index"],
                tenant_id=sample["tenant_id"],
                task_type=sample["task_type"],
                est_cpu=float(sample["est_cpu"]),
                est_mem_gb=float(sample["est_mem_gb"]),
                duration_s=sample["duration_s"],
                arrival_s=arrival,
                deadline_s=deadline,
                priority=sample["priority"],
                preloaded=sample["preloaded"],
            )
        )
    tasks.sort(key=lambda task: (task.arrival_s, task.index))

    digest_input = "\n".join(
        f"{profile.seed}|{task.index}|{task.id}|{task.tenant_id}|{task.arrival_s:.3f}"
        for task in tasks
    )
    digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()

    steady_end = profile.ramp_s + profile.steady_s
    steady_count = sum(
        1
        for task in tasks
        if not task.preloaded and profile.ramp_s <= task.arrival_s < steady_end
    )
    scheduled_offsets = [task.arrival_s for task in tasks if not task.preloaded]
    return ArrivalPlan(
        profile=profile,
        tasks=tuple(tasks),
        digest=digest,
        steady_count=steady_count,
        measured_burst_peak_per_s=_sliding_peak_per_s(scheduled_offsets),
        tenant_distribution=distribution,
        total_arrivals=len(tasks),
        scheduled_arrivals=len(scheduled_offsets),
    )


_PROFILE_FIELDS = {item.name for item in fields(LoadProfile)}


def load_profile(document: Mapping[str, Any], *, base: LoadProfile | None = None) -> LoadProfile:
    """Build a profile from YAML/JSON mapping; unknown keys are rejected."""

    if not isinstance(document, Mapping):
        raise TypeError("profile document must be a mapping")
    values = dict(base.to_dict()) if base is not None else {}
    unknown = set(document) - _PROFILE_FIELDS
    if unknown:
        raise ValueError(f"unknown profile keys: {sorted(unknown)}")
    for key, value in document.items():
        if key == "task_type_weights":
            if isinstance(value, Mapping):
                values[key] = tuple((str(k), float(v)) for k, v in value.items())
            else:
                values[key] = tuple((str(item[0]), float(item[1])) for item in value)
        elif key == "resource_mix":
            values[key] = tuple(
                (float(item[0]), float(item[1]), float(item[2])) for item in value
            )
        elif key in {"window_open"}:
            values[key] = bool(value)
        elif key in {"tenants", "tasks", "max_running", "initial_backlog", "batch_max", "seed", "max_attempts", "max_preemptions"}:
            values[key] = int(value)
        elif key in _PROFILE_FIELDS:
            values[key] = float(value) if isinstance(value, (int, float)) else value
    return LoadProfile(**values)