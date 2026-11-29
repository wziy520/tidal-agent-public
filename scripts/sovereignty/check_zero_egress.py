"""Zero-egress acceptance check (Spec 10 §3.2.5).

Consumes a connection inventory (for example ``ss -tunp`` or a packet-capture
export) and fails if any destination leaves the internal address space.  The
inventory format is a JSON list of ``{"dst": "...", "port": 443}`` objects.

This script never opens a socket itself; it is safe to run inside an airgapped
cluster and is wired into the deployment test suite.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = ["EgressReport", "evaluate_connections", "internal_address"]

INTERNAL_CIDRS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)
INTERNAL_SUFFIXES = (".internal", ".corp.internal", ".svc", ".local")


@dataclass(frozen=True)
class EgressReport:
    passed: bool
    violations: tuple[str, ...]
    checked: int


def internal_address(destination: str) -> bool:
    value = destination.strip().strip("[]").lower()
    if not value:
        return False
    if value.endswith(INTERNAL_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    return any(address in network for network in INTERNAL_CIDRS)


def evaluate_connections(
    connections: Iterable[Mapping[str, object]],
) -> EgressReport:
    violations: list[str] = []
    checked = 0
    for item in connections:
        destination = str(item.get("dst", "")).strip()
        if not destination:
            continue
        checked += 1
        if not internal_address(destination):
            port = item.get("port", "")
            violations.append(f"{destination}:{port}" if port != "" else destination)
    return EgressReport(
        passed=not violations,
        violations=tuple(sorted(set(violations))),
        checked=checked,
    )


def _load(path: str | None) -> list[Mapping[str, object]]:
    if path in {None, "-"}:
        document = json.load(sys.stdin)
    else:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, list):
        raise SystemExit("connection inventory must be a JSON list")
    return [item for item in document if isinstance(item, dict)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", nargs="?", help="JSON file or '-' for stdin")
    args = parser.parse_args(argv)
    report = evaluate_connections(_load(args.inventory))
    print(json.dumps({"passed": report.passed, "checked": report.checked,
                      "violations": list(report.violations)}, ensure_ascii=False))
    return 0 if report.passed else 1


if __name__ == "__main__":  # pragma: no cover - CLI entrypoint
    raise SystemExit(main())