#!/usr/bin/env python3
"""Diff two Prometheus text snapshots from the kind control plane.

Used around the real multi-node load phases to report the control-plane write
rate and apiserver / etcd latency that the 10k extrapolation relies on.
Only the Python standard library is used so the script runs outside the
platform virtualenv.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+([^\s]+)")
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')
WRITE_VERBS = ("POST", "PUT", "PATCH", "DELETE")


def parse_snapshot(path: Path) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        match = LINE_RE.match(line)
        if not match:
            continue
        name, raw_labels, value = match.groups()
        try:
            number = float(value)
        except ValueError:
            continue
        labels = tuple(sorted(LABEL_RE.findall(raw_labels or "")))
        samples[(name, labels)] = number
    return samples


def _sum_delta(
    before: dict, after: dict, name: str, label_filter: dict[str, str] | None = None
) -> float:
    total = 0.0
    for key, value in after.items():
        metric, labels = key
        if metric != name:
            continue
        label_map = dict(labels)
        if label_filter and any(label_map.get(k) != v for k, v in label_filter.items()):
            continue
        previous = before.get(key, 0.0)
        total += max(0.0, value - previous)
    return total


def _gauge(after: dict, name: str) -> float | None:
    values = [value for (metric, _labels), value in after.items() if metric == name]
    return sum(values) if values else None


def _bucket_deltas(
    before: dict, after: dict, name: str, label_filter: dict[str, str] | None = None
) -> dict[float, float]:
    buckets: dict[float, float] = {}
    for key, value in after.items():
        metric, labels = key
        if metric != name:
            continue
        label_map = dict(labels)
        if label_filter and any(label_map.get(k) != v for k, v in label_filter.items()):
            continue
        raw_le = label_map.get("le")
        if raw_le is None:
            continue
        bound = math.inf if raw_le == "+Inf" else float(raw_le)
        previous = before.get(key, 0.0)
        buckets[bound] = buckets.get(bound, 0.0) + max(0.0, value - previous)
    return buckets


def _quantile(buckets: dict[float, float], q: float) -> float | None:
    if not buckets:
        return None
    ordered = sorted(buckets.items())
    total = ordered[-1][1]
    if total <= 0:
        return None
    rank = q * total
    lower_bound = 0.0
    lower_count = 0.0
    for bound, cumulative in ordered:
        if math.isinf(bound):
            return lower_bound
        if cumulative >= rank:
            span = cumulative - lower_count
            if span <= 0:
                return bound
            fraction = (rank - lower_count) / span
            return lower_bound + fraction * (bound - lower_bound)
        lower_bound = bound
        lower_count = cumulative
    return lower_bound


def diff(before_path: Path, after_path: Path, elapsed_s: float) -> dict:
    before = parse_snapshot(before_path)
    after = parse_snapshot(after_path)
    write_requests = {
        verb: _sum_delta(before, after, "apiserver_request_total", {"verb": verb})
        for verb in WRITE_VERBS
    }
    write_total = sum(write_requests.values())
    post_buckets = _bucket_deltas(
        before, after, "apiserver_request_duration_seconds_bucket", {"verb": "POST"}
    )
    fsync_buckets = _bucket_deltas(
        before, after, "etcd_disk_wal_fsync_duration_seconds_bucket"
    )
    etcd_request_buckets = _bucket_deltas(
        before, after, "etcd_request_duration_seconds_bucket"
    )
    response_sizes = _sum_delta(before, after, "apiserver_response_sizes_sum")
    return {
        "elapsed_s": round(elapsed_s, 3),
        "apiserver_write_requests": {k: int(v) for k, v in write_requests.items()},
        "apiserver_write_requests_total": int(write_total),
        "apiserver_write_qps": round(write_total / elapsed_s, 3) if elapsed_s > 0 else None,
        "apiserver_post_latency_ms": {
            "p50": _quantile(post_buckets, 0.50),
            "p95": _quantile(post_buckets, 0.95),
            "p99": _quantile(post_buckets, 0.99),
        },
        "etcd_wal_fsync_latency_ms": {
            "p50": _quantile(fsync_buckets, 0.50),
            "p95": _quantile(fsync_buckets, 0.95),
            "p99": _quantile(fsync_buckets, 0.99),
        },
        "etcd_request_latency_ms": {
            "p50": _quantile(etcd_request_buckets, 0.50),
            "p95": _quantile(etcd_request_buckets, 0.95),
            "p99": _quantile(etcd_request_buckets, 0.99),
        },
        "etcd_db_size_bytes": _gauge(after, "etcd_mvcc_db_total_size_in_bytes"),
        "etcd_leader_changes": _gauge(after, "etcd_server_leader_changes_seen_total"),
        "apiserver_inflight_mutating": _gauge(
            after, "apiserver_current_inflight_requests"
        ),
        "apiserver_response_bytes_total": int(response_sizes),
    }


def _ms(value: float | None) -> str:
    return f"{value * 1000:.2f}" if value is not None else "N/A"


def render(result: dict) -> str:
    lines = [
        f"- elapsed: {result['elapsed_s']}s",
        (
            f"- apiserver writes: {result['apiserver_write_requests_total']} "
            f"({result['apiserver_write_qps']} QPS)"
        ),
        (
            "- apiserver POST p50/p95/p99: "
            f"{_ms(result['apiserver_post_latency_ms']['p50'])} / "
            f"{_ms(result['apiserver_post_latency_ms']['p95'])} / "
            f"{_ms(result['apiserver_post_latency_ms']['p99'])} ms"
        ),
        (
            "- etcd WAL fsync p50/p95/p99: "
            f"{_ms(result['etcd_wal_fsync_latency_ms']['p50'])} / "
            f"{_ms(result['etcd_wal_fsync_latency_ms']['p95'])} / "
            f"{_ms(result['etcd_wal_fsync_latency_ms']['p99'])} ms"
        ),
        (
            "- apiserver->etcd request p50/p95/p99: "
            f"{_ms(result['etcd_request_latency_ms']['p50'])} / "
            f"{_ms(result['etcd_request_latency_ms']['p95'])} / "
            f"{_ms(result['etcd_request_latency_ms']['p99'])} ms"
        ),
        f"- etcd db size: {result['etcd_db_size_bytes']} bytes",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    diff_parser = sub.add_parser("diff", help="diff before/after snapshots")
    diff_parser.add_argument("before", type=Path)
    diff_parser.add_argument("after", type=Path)
    diff_parser.add_argument("--elapsed", type=float, required=True)
    diff_parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    result = diff(args.before, args.after, args.elapsed)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(render(result))
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())