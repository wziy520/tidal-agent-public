"""Command line entry point: ``python -m loadgen.cli`` (US-020).

Fake mode is fully self-contained (no cluster/PG).  Real mode submits to a
running apiserver over HTTP and refuses contexts containing ``prod`` unless
``--allow-prod`` is passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from loadgen.generator import build_arrival_plan, load_profile
from loadgen.model import LoadProfile
from loadgen.report import build_report, render_markdown, write_reports
from loadgen.sim import run_simulation
from loadgen.submitter import HttpSubmitter

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
DEFAULT_SCENARIO = "10k-steady"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="loadgen",
        description="TidalAgent 万级任务压测（fake-first）",
    )
    parser.add_argument(
        "--scenario",
        default=DEFAULT_SCENARIO,
        help="scenario name under scenarios/ or a path to YAML",
    )
    parser.add_argument("--mode", choices=("fake", "real"), default="fake")
    parser.add_argument(
        "--transport",
        choices=("http", "k8s"),
        default="http",
        help="real-mode target: apiserver HTTP submit or direct Kubernetes Jobs",
    )
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--scale", type=float, default=1.0, help="scale task count")
    parser.add_argument("--duration", type=float, default=None, help="override steady_s")
    parser.add_argument("--report-dir", default="reports")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default="")
    parser.add_argument("--context", default="", help="kube context (prod guard)")
    parser.add_argument("--allow-prod", action="store_true")
    parser.add_argument("--concurrency", type=int, default=50)
    # Real Kubernetes transport (kind / any reachable cluster).
    parser.add_argument("--kube-context", default="", help="kubeconfig context")
    parser.add_argument("--namespace", default="tidal-loadtest")
    parser.add_argument("--image", default="busybox:1.36")
    parser.add_argument("--jobs", type=int, default=0, help="override Job count")
    parser.add_argument("--job-duration-s", type=float, default=3.0)
    parser.add_argument("--job-timeout-s", type=float, default=900.0)
    parser.add_argument("--scale-backoff-limit", type=int, default=5)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=0,
        help="run scale Jobs in waves of N (0 = submit all at once)",
    )
    parser.add_argument("--request-cpu", default="5m")
    parser.add_argument("--request-memory", default="8Mi")
    # P2 production 10k mode: safety guards, paced submission and wave control.
    parser.add_argument(
        "--production",
        action="store_true",
        help="enable multi-node production guards (required for >=5000 Jobs)",
    )
    parser.add_argument(
        "--confirm-production",
        action="store_true",
        help="explicitly confirm a >=5000-Job run on a real cluster",
    )
    parser.add_argument(
        "--min-nodes", type=int, default=50, help="minimum schedulable nodes in production"
    )
    parser.add_argument("--force", action="store_true", help="override node-count guard")
    parser.add_argument(
        "--submit-rate",
        type=float,
        default=0.0,
        help="max Job creations per second (0 = concurrency-limited)",
    )
    parser.add_argument(
        "--wave-pause-s", type=float, default=0.0, help="pause between submission waves"
    )
    parser.add_argument(
        "--wave-cleanup",
        choices=("auto", "always", "never"),
        default="auto",
        help="delete completed waves between batches (auto: only without Kueue)",
    )
    parser.add_argument("--preempt-low", type=int, default=0)
    parser.add_argument("--preempt-high", type=int, default=0)
    parser.add_argument("--preempt-cpu", default="60m")
    parser.add_argument("--preempt-memory", default="32Mi")
    parser.add_argument("--preempt-duration-s", type=float, default=90.0)
    parser.add_argument("--preempt-timeout-s", type=float, default=300.0)
    # Kueue admission / quota verification (multi-node real mode).
    parser.add_argument(
        "--kueue-queue",
        default="",
        help="Kueue LocalQueue name; Jobs are created suspended with the queue label",
    )
    parser.add_argument("--kueue-cluster-queue", default="tidal-cq")
    parser.add_argument(
        "--kueue-suite",
        action="store_true",
        help="run quota/borrowing/preemption/HoldAndDrain phases after the scale phase",
    )
    parser.add_argument("--kueue-namespace", default="tidal-kueue")
    parser.add_argument("--kueue-quota-cpu", type=float, default=4.0)
    parser.add_argument("--kueue-quota-jobs", type=int, default=60)
    parser.add_argument("--kueue-job-cpu", default="100m")
    parser.add_argument("--kueue-job-duration-s", type=float, default=3.0)
    parser.add_argument("--kueue-timeout-s", type=float, default=300.0)
    parser.add_argument("--kueue-borrow-jobs", type=int, default=0)
    parser.add_argument("--kueue-borrow-namespace", default="tidal-borrow")
    parser.add_argument("--kueue-borrow-queue", default="tidal-borrow-lq")
    parser.add_argument("--kueue-borrow-nominal-cpu", type=float, default=1.0)
    parser.add_argument("--kueue-borrow-limit-cpu", type=float, default=3.0)
    parser.add_argument("--kueue-preempt-low", type=int, default=0)
    parser.add_argument("--kueue-preempt-high", type=int, default=0)
    parser.add_argument("--kueue-preempt-duration-s", type=float, default=30.0)
    parser.add_argument("--kueue-hold-drain-jobs", type=int, default=0)
    parser.add_argument("--kueue-hold-drain-duration-s", type=float, default=30.0)
    return parser.parse_args(argv)


def resolve_scenario(name: str) -> Path:
    candidate = Path(name)
    if candidate.is_file():
        return candidate
    path = SCENARIO_DIR / f"{name}.yaml"
    if not path.is_file():
        raise SystemExit(f"unknown scenario: {name} (looked in {SCENARIO_DIR})")
    return path


def load_scenario_profile(name: str) -> LoadProfile:
    import yaml

    document = yaml.safe_load(resolve_scenario(name).read_text(encoding="utf-8"))
    return load_profile(document.get("profile", document))


def scaled_profile(profile: LoadProfile, args: argparse.Namespace) -> LoadProfile:
    updates: dict[str, object] = {}
    if args.seed is not None:
        updates["seed"] = int(args.seed)
    if args.scale <= 0:
        raise SystemExit("--scale must be > 0")
    if args.scale != 1.0:
        tasks = max(10, int(profile.tasks * args.scale))
        backlog = min(tasks, int(profile.initial_backlog * args.scale))
        updates["tasks"] = tasks
        updates["initial_backlog"] = backlog
    if args.duration is not None:
        if args.duration <= 0:
            raise SystemExit("--duration must be > 0")
        updates["steady_s"] = float(args.duration)
    return replace(profile, **updates)


def _run_fake(profile: LoadProfile, args: argparse.Namespace, scenario: str) -> int:
    result = asyncio.run(run_simulation(profile))
    plan = build_arrival_plan(profile)
    report = build_report(
        scenario=scenario,
        profile=profile,
        plan=plan,
        result=result,
        mode="fake",
    )
    markdown_path, json_path = write_reports(report, args.report_dir)
    print(render_markdown(report))
    print(f"[loadgen] report: {markdown_path} / {json_path}")
    return 0 if report.passed else 1


async def _run_real(profile: LoadProfile, args: argparse.Namespace, scenario: str) -> int:
    from loadgen.production import ScaleGuard, scale_guard_errors

    guard_errors = scale_guard_errors(
        ScaleGuard(
            jobs=profile.tasks,
            production=bool(args.production),
            confirm_production=bool(args.confirm_production),
            node_count=None,
            min_nodes=args.min_nodes,
            force=bool(args.force),
            context=args.context,
            allow_prod=bool(args.allow_prod),
        )
    )
    if guard_errors:
        for error in guard_errors:
            print(f"[loadgen] {error}", file=sys.stderr)
        return 2
    if "prod" in args.context.lower() and not args.allow_prod:
        print(
            "[loadgen] refusing prod context without --allow-prod", file=sys.stderr
        )
        return 2
    if not args.token:
        print("[loadgen] --token is required in real mode", file=sys.stderr)
        return 2
    plan = build_arrival_plan(profile)
    submitter = HttpSubmitter(
        args.base_url, args.token, concurrency=args.concurrency
    )
    stats = await submitter.submit_all(plan.tasks)
    summary = {
        "scenario": scenario,
        "mode": "real",
        "seed": profile.seed,
        "digest": plan.digest,
        "submitted": stats.submitted,
        "failed": stats.failed,
        "duplicates": stats.duplicates,
        "retries": stats.retries,
        "note": "run collector/Prometheus reconciliation after the soak window",
    }
    target = Path(args.report_dir)
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"loadgen-{scenario}-real-submission.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if stats.failed == 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    profile = scaled_profile(load_scenario_profile(args.scenario), args)
    if args.mode == "fake":
        return _run_fake(profile, args, args.scenario)
    if args.transport == "k8s":
        from loadgen.k8s_real import run_k8s_real

        return asyncio.run(run_k8s_real(profile, args))
    return asyncio.run(_run_real(profile, args, args.scenario))


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())