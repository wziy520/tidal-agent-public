#!/usr/bin/env python3
"""Restore a PostgreSQL base backup into a temporary namespace.

Dry-run by default: prints the exact commands without touching any database.
Restoring into a production namespace requires ``--force-prod`` and is only
allowed for break-glass scenarios.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

PROD_NAMESPACES = frozenset({"tidal-system", "prod", "production"})
_DSN_PASSWORD = re.compile(r"(://[^:/@]+:)[^@]*@")


def mask_dsn(dsn: str) -> str:
    """Redact the password component before printing commands to logs."""

    return _DSN_PASSWORD.sub(r"\1***@", dsn)


def display_command(command: Sequence[str]) -> str:
    return " ".join(mask_dsn(part) for part in command)


@dataclass(frozen=True)
class RestorePlan:
    backup_path: str
    target_namespace: str
    pg_dsn: str
    jobs: int = 4
    dry_run: bool = True
    force_prod: bool = False


def validate_restore_plan(plan: RestorePlan) -> None:
    namespace = plan.target_namespace.strip().lower()
    if not plan.backup_path.strip():
        raise ValueError("backup path is required")
    if not plan.pg_dsn.strip():
        raise ValueError("pg dsn is required")
    if not plan.force_prod and (
        namespace in PROD_NAMESPACES or "prod" in namespace
    ):
        raise ValueError(
            f"refusing to restore into production namespace {plan.target_namespace!r}; "
            "use --force-prod only for break-glass"
        )
    if plan.jobs < 1:
        raise ValueError("jobs must be >= 1")


def build_restore_commands(plan: RestorePlan) -> tuple[tuple[str, ...], ...]:
    """Return deterministic commands; callers may dry-run or execute them."""

    return (
        (
            "pg_restore",
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--jobs",
            str(plan.jobs),
            "--dbname",
            plan.pg_dsn,
            plan.backup_path,
        ),
        (
            "psql",
            plan.pg_dsn,
            "--no-psqlrc",
            "--tuples-only",
            "--command",
            "SELECT count(*) FROM alembic_version;",
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-path", required=True)
    parser.add_argument("--target-namespace", default="tidal-dr-restore")
    parser.add_argument("--pg-dsn", required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--force-prod", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    plan = RestorePlan(
        backup_path=args.backup_path,
        target_namespace=args.target_namespace,
        pg_dsn=args.pg_dsn,
        jobs=args.jobs,
        dry_run=not args.execute,
        force_prod=args.force_prod,
    )
    try:
        validate_restore_plan(plan)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for command in build_restore_commands(plan):
        print(display_command(command))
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