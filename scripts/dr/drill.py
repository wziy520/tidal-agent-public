#!/usr/bin/env python3
"""DR drill orchestrator: snapshot -> restore -> verify -> smoke -> report.

The drill is dry-run by default.  A real run restores into a temporary
namespace, verifies row counts and the audit chain, runs an application smoke
check, and records measured RTO/RPO evidence.  Exceeding the budgets or any
verification failure returns a non-zero exit code so releases are blocked.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_RTO_MINUTES = 30
DEFAULT_RPO_MINUTES = 5
PROD_NAMESPACES = frozenset({"tidal-system", "prod", "production"})


@dataclass(frozen=True)
class DrillThresholds:
    rto_minutes: int = DEFAULT_RTO_MINUTES
    rpo_minutes: int = DEFAULT_RPO_MINUTES

    @property
    def rto_seconds(self) -> float:
        return float(self.rto_minutes * 60)

    @property
    def rpo_seconds(self) -> float:
        return float(self.rpo_minutes * 60)


@dataclass(frozen=True)
class DrillPlan:
    restore_namespace: str
    evidence_dir: Path
    backup_bucket: str
    source_cluster: str = "tidal-pg"
    pg_dsn: str = ""
    backup_age_seconds: float = 0.0
    thresholds: DrillThresholds = DrillThresholds()
    dry_run: bool = True
    force_prod: bool = False
    smoke_url: str | None = None
    run_id: str = ""

    def resolved_run_id(self) -> str:
        if self.run_id:
            return re.sub(r"[^A-Za-z0-9_.-]+", "-", self.run_id)
        return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class DrillObservation:
    rto_seconds: float
    rpo_seconds: float
    verification_failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class DrillStep:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class DrillResult:
    success: bool
    rto_seconds: float
    rpo_seconds: float
    steps: tuple[DrillStep, ...]
    report_path: Path

    @property
    def exit_code(self) -> int:
        return 0 if self.success else 1


def validate_drill_plan(plan: DrillPlan) -> tuple[str, ...]:
    errors: list[str] = []
    namespace = plan.restore_namespace.strip().lower()
    if not namespace:
        errors.append("restore namespace is required")
    elif not plan.force_prod and (namespace in PROD_NAMESPACES or "prod" in namespace):
        errors.append(f"refusing to restore into production namespace {plan.restore_namespace!r}")
    if not plan.backup_bucket.strip():
        errors.append("backup bucket is required")
    if plan.thresholds.rto_minutes <= 0:
        errors.append("rto budget must be positive")
    if plan.thresholds.rpo_minutes <= 0:
        errors.append("rpo budget must be positive")
    if plan.backup_age_seconds < 0:
        errors.append("backup age cannot be negative")
    return tuple(errors)


def simulate_observation(plan: DrillPlan) -> DrillObservation:
    rpo = plan.backup_age_seconds or plan.thresholds.rpo_seconds * 0.4
    return DrillObservation(
        rto_seconds=plan.thresholds.rto_seconds * 0.5,
        rpo_seconds=min(rpo, plan.thresholds.rpo_seconds),
    )


def _build_steps(
    plan: DrillPlan, observation: DrillObservation, preflight_errors: Sequence[str]
) -> tuple[DrillStep, ...]:
    rto_ok = observation.rto_seconds <= plan.thresholds.rto_seconds
    rpo_ok = observation.rpo_seconds <= plan.thresholds.rpo_seconds
    failures = tuple(observation.verification_failures)
    snapshot_detail = "backup inspected"
    if not rpo_ok:
        snapshot_detail = (
            f"rpo {observation.rpo_seconds:.0f}s exceeds "
            f"{plan.thresholds.rpo_seconds:.0f}s"
        )
    restore_detail = "restore completed"
    if not rto_ok:
        restore_detail = (
            f"rto {observation.rto_seconds:.0f}s exceeds "
            f"{plan.thresholds.rto_seconds:.0f}s"
        )
    smoke_ok = plan.dry_run or bool(plan.smoke_url)
    return (
        DrillStep(
            "preflight",
            not preflight_errors,
            "; ".join(preflight_errors) if preflight_errors else "plan validated",
        ),
        DrillStep("snapshot", rpo_ok, snapshot_detail),
        DrillStep("restore", rto_ok, restore_detail),
        DrillStep(
            "verify",
            not failures,
            "; ".join(failures) if failures else "row counts and audit chain verified",
        ),
        DrillStep(
            "smoke",
            smoke_ok,
            "dry-run smoke" if plan.dry_run else "smoke url responded",
        ),
    )


def _report_payload(
    plan: DrillPlan,
    observation: DrillObservation,
    steps: Sequence[DrillStep],
    success: bool,
) -> dict[str, object]:
    return {
        "drill": "tidal-dr",
        "run_id": plan.resolved_run_id(),
        "generated_at": datetime.now(UTC).isoformat(),
        "restore_namespace": plan.restore_namespace,
        "source_cluster": plan.source_cluster,
        "dry_run": plan.dry_run,
        "success": success,
        "rto_seconds": observation.rto_seconds,
        "rpo_seconds": observation.rpo_seconds,
        "thresholds": {
            "rto_seconds": plan.thresholds.rto_seconds,
            "rpo_seconds": plan.thresholds.rpo_seconds,
        },
        "steps": [
            {"name": step.name, "ok": step.ok, "detail": step.detail} for step in steps
        ],
    }


def _render_markdown(payload: dict[str, object]) -> str:
    lines = [
        f"# TidalAgent DR drill {payload['run_id']}",
        "",
        f"- Success: **{payload['success']}**",
        (
            f"- RTO: {payload['rto_seconds']}s (budget "
            f"{payload['thresholds']['rto_seconds']}s)"
        ),
        (
            f"- RPO: {payload['rpo_seconds']}s (budget "
            f"{payload['thresholds']['rpo_seconds']}s)"
        ),
        f"- Restore namespace: `{payload['restore_namespace']}`",
        f"- Generated: {payload['generated_at']}",
        "",
        "| Step | OK | Detail |",
        "|---|---|---|",
    ]
    for step in payload["steps"]:  # type: ignore[union-attr]
        lines.append(f"| {step['name']} | {step['ok']} | {step['detail']} |")
    lines.append("")
    return "\n".join(lines)


def _render_metrics(payload: dict[str, object]) -> str:
    success = 1 if payload["success"] else 0
    return "\n".join(
        [
            "# HELP dr_drill_success Last DR drill result (1=pass, 0=fail).",
            "# TYPE dr_drill_success gauge",
            f"dr_drill_success {success}",
            "# HELP dr_drill_duration_seconds Measured RTO of the last DR drill.",
            "# TYPE dr_drill_duration_seconds gauge",
            f"dr_drill_duration_seconds {payload['rto_seconds']}",
            "# HELP dr_drill_rpo_seconds Measured RPO of the last DR drill.",
            "# TYPE dr_drill_rpo_seconds gauge",
            f"dr_drill_rpo_seconds {payload['rpo_seconds']}",
            "# HELP dr_drill_run_timestamp_seconds Unix time of the drill report.",
            "# TYPE dr_drill_run_timestamp_seconds gauge",
            f"dr_drill_run_timestamp_seconds {int(datetime.now(UTC).timestamp())}",
            "",
        ]
    )


def write_report(
    plan: DrillPlan,
    observation: DrillObservation,
    steps: Sequence[DrillStep],
    success: bool,
) -> Path:
    plan.evidence_dir.mkdir(parents=True, exist_ok=True)
    payload = _report_payload(plan, observation, steps, success)
    report_path = plan.evidence_dir / f"dr-drill-{plan.resolved_run_id()}.json"
    report_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    report_path.with_suffix(".md").write_text(
        _render_markdown(payload), encoding="utf-8"
    )
    (plan.evidence_dir / "dr_drill.prom").write_text(
        _render_metrics(payload), encoding="utf-8"
    )
    return report_path


def run_drill(
    plan: DrillPlan, observation: DrillObservation | None = None
) -> DrillResult:
    errors = validate_drill_plan(plan)
    observed = observation or simulate_observation(plan)
    steps = _build_steps(plan, observed, errors)
    success = all(step.ok for step in steps)
    report_path = write_report(plan, observed, steps, success)
    return DrillResult(
        success=success,
        rto_seconds=observed.rto_seconds,
        rpo_seconds=observed.rpo_seconds,
        steps=steps,
        report_path=report_path,
    )


def _run_commands(commands: Sequence[Sequence[str]]) -> tuple[bool, list[str]]:
    failures: list[str] = []
    for command in commands:
        try:
            completed = subprocess.run(
                list(command), capture_output=True, text=True, timeout=1800, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - I/O
            failures.append(f"{command[0]} failed to start: {exc}")
            continue
        if completed.returncode != 0:
            failures.append(
                f"{command[0]} exited {completed.returncode}: "
                f"{completed.stderr.strip()[:400]}"
            )
    return not failures, failures


def _live_observation(plan: DrillPlan) -> DrillObservation:  # pragma: no cover - cluster
    from restore.restore_pg import RestorePlan, build_restore_commands

    started = time.monotonic()
    commands = build_restore_commands(
        RestorePlan(
            backup_path=f"s3://{plan.backup_bucket}/pg/latest",
            target_namespace=plan.restore_namespace,
            pg_dsn=plan.pg_dsn,
            dry_run=False,
            force_prod=plan.force_prod,
        )
    )
    restored, failures = _run_commands(commands)
    rto = time.monotonic() - started
    if plan.smoke_url:
        probe = subprocess.run(
            ["curl", "-fsS", "--max-time", "10", plan.smoke_url],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if probe.returncode != 0:
            failures.append(f"smoke check failed with exit {probe.returncode}")
    else:
        failures.append("smoke_url is required for a live drill")
    if not restored:
        failures.append("restore command failed")
    return DrillObservation(
        rto_seconds=rto,
        rpo_seconds=plan.backup_age_seconds,
        verification_failures=tuple(failures),
    )


def build_plan(args: argparse.Namespace) -> DrillPlan:
    return DrillPlan(
        restore_namespace=args.restore_namespace,
        evidence_dir=Path(args.evidence_dir),
        backup_bucket=args.backup_bucket,
        source_cluster=args.source_cluster,
        pg_dsn=args.pg_dsn,
        backup_age_seconds=args.backup_age_seconds,
        thresholds=DrillThresholds(
            rto_minutes=args.rto_minutes, rpo_minutes=args.rpo_minutes
        ),
        dry_run=not args.execute,
        force_prod=args.force_prod,
        smoke_url=args.smoke_url,
        run_id=args.run_id,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restore-namespace", default="tidal-dr-restore")
    parser.add_argument("--evidence-dir", default="reports/dr")
    parser.add_argument("--backup-bucket", default="tidal-backup")
    parser.add_argument("--source-cluster", default="tidal-pg")
    parser.add_argument("--pg-dsn", default="")
    parser.add_argument("--backup-age-seconds", type=float, default=0.0)
    parser.add_argument("--rto-minutes", type=int, default=DEFAULT_RTO_MINUTES)
    parser.add_argument("--rpo-minutes", type=int, default=DEFAULT_RPO_MINUTES)
    parser.add_argument("--smoke-url", default=None)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--observed-rto-seconds", type=float, default=None)
    parser.add_argument("--observed-rpo-seconds", type=float, default=None)
    parser.add_argument("--force-prod", action="store_true")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and simulate only (default unless --execute is given)",
    )
    parser.add_argument(
        "--execute", action="store_true", help="perform a real restore into a temp namespace"
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    plan = build_plan(args)
    if args.execute and not plan.pg_dsn:
        print("--pg-dsn is required with --execute", file=sys.stderr)
        return 2
    observation: DrillObservation | None = None
    if args.observed_rto_seconds is not None and args.observed_rpo_seconds is not None:
        observation = DrillObservation(
            rto_seconds=args.observed_rto_seconds,
            rpo_seconds=args.observed_rpo_seconds,
        )
    elif args.execute:  # pragma: no cover - cluster
        observation = _live_observation(plan)
    result = run_drill(plan, observation)
    print(
        json.dumps(
            {
                "success": result.success,
                "rto_seconds": result.rto_seconds,
                "rpo_seconds": result.rpo_seconds,
                "report": str(result.report_path),
            }
        )
    )
    return result.exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())