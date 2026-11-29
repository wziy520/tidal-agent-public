#!/usr/bin/env python3
"""Mirror backup/artifact buckets into a temporary MinIO deployment.

Dry-run by default.  Production bucket targets require ``--force-prod``.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class MinioRestorePlan:
    source: str
    target: str
    endpoint: str
    dry_run: bool = True
    force_prod: bool = False


def validate_minio_plan(plan: MinioRestorePlan) -> None:
    if not plan.source.strip() or not plan.target.strip():
        raise ValueError("source and target are required")
    if not plan.endpoint.strip():
        raise ValueError("endpoint is required")
    if not plan.force_prod and "prod" in plan.target.lower():
        raise ValueError(
            f"refusing to mirror into production target {plan.target!r}; "
            "use --force-prod only for break-glass"
        )


def build_minio_commands(plan: MinioRestorePlan) -> tuple[tuple[str, ...], ...]:
    return (
        ("mc", "alias", "set", "dr", plan.endpoint),
        ("mc", "version", "enable", plan.target),
        ("mc", "mirror", "--preserve", "--retry", plan.source, plan.target),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--force-prod", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    plan = MinioRestorePlan(
        source=args.source,
        target=args.target,
        endpoint=args.endpoint,
        dry_run=not args.execute,
        force_prod=args.force_prod,
    )
    try:
        validate_minio_plan(plan)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for command in build_minio_commands(plan):
        print(" ".join(command))
        if not plan.dry_run:
            completed = subprocess.run(
                list(command), capture_output=True, text=True, check=False
            )
            if completed.returncode != 0:
                print(completed.stderr.strip(), file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())