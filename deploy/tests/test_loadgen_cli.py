"""T-LOAD-04 and CLI/scenario contracts for loadgen."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from conftest import REPO_ROOT
from loadgen.cli import main, parse_args
from loadgen.fault_injection import FaultInjector, FaultPlan
from loadgen.generator import build_arrival_plan, load_profile
from loadgen.model import LoadProfile
from loadgen.submitter import InMemorySubmitter

SCENARIO_DIR = REPO_ROOT / "scripts" / "loadgen" / "scenarios"


@pytest.mark.parametrize(
    "name", ["10k-steady.yaml", "5x-burst.yaml", "preemption.yaml"]
)
def test_scenarios_parse(name: str) -> None:
    document = yaml.safe_load((SCENARIO_DIR / name).read_text(encoding="utf-8"))
    profile = load_profile(document.get("profile", document))
    assert profile.tasks > 0
    assert profile.rate_per_s > 0
    assert profile.max_running > 0


def test_10k_scenario_shape() -> None:
    document = yaml.safe_load(
        (SCENARIO_DIR / "10k-steady.yaml").read_text(encoding="utf-8")
    )
    profile = load_profile(document.get("profile", document))
    assert profile.tasks >= 20_000
    assert profile.initial_backlog >= 10_000
    assert profile.max_running == 1000
    assert profile.rate_per_s == pytest.approx(1.7)
    assert profile.burst_rate_per_s == pytest.approx(5.1)


def test_burst_scenario_has_3x_margin() -> None:
    document = yaml.safe_load(
        (SCENARIO_DIR / "5x-burst.yaml").read_text(encoding="utf-8")
    )
    profile = load_profile(document.get("profile", document))
    assert profile.burst_rate_per_s >= profile.rate_per_s * 3


def test_preemption_scenario_enables_injection() -> None:
    document = yaml.safe_load(
        (SCENARIO_DIR / "preemption.yaml").read_text(encoding="utf-8")
    )
    profile = load_profile(document.get("profile", document))
    assert profile.preempt_interval_s > 0
    assert profile.preempt_fraction > 0


def test_parse_args_defaults() -> None:
    args = parse_args(["--mode", "fake", "--scenario", "10k-steady"])
    assert args.mode == "fake"
    assert args.scenario == "10k-steady"
    assert args.seed is None


def test_cli_fake_smoke_writes_reports(tmp_path: Path) -> None:
    exit_code = main(
        [
            "--mode",
            "fake",
            "--scenario",
            "10k-steady",
            "--scale",
            "0.01",
            "--seed",
            "11",
            "--report-dir",
            str(tmp_path),
        ]
    )
    assert exit_code == 0
    markdown = list(tmp_path.glob("loadgen-*.md"))
    json_files = list(tmp_path.glob("loadgen-*.json"))
    assert len(markdown) == 1
    assert len(json_files) == 1
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert payload["scenario"] == "10k-steady"
    assert payload["seed"] == 11
    assert payload["mode"] == "fake"
    assert "PASS" in payload["result"] or "FAIL" in payload["result"]


def test_fault_injector_deterministic_bounds() -> None:
    plan = FaultPlan(
        retryable_fail_rate=0.05, fatal_fail_rate=0.02, seed=3
    )
    injector = FaultInjector(plan)
    outcomes = [injector.outcome_for(f"task-{i}", attempt=1) for i in range(5000)]
    retryable = outcomes.count(2)
    fatal = outcomes.count(1)
    assert 0.03 <= retryable / 5000 <= 0.07
    assert 0.01 <= fatal / 5000 <= 0.035
    replay = FaultInjector(plan)
    assert outcomes == [
        replay.outcome_for(f"task-{i}", attempt=1) for i in range(5000)
    ]
    assert injector.outcome_for("task-1", attempt=1) != -1


def test_fault_injector_preemption_selection() -> None:
    plan = FaultPlan(retryable_fail_rate=0.0, fatal_fail_rate=0.0, seed=5)
    injector = FaultInjector(plan)
    selected = injector.select_preemptions(
        [f"t{i}" for i in range(1000)], fraction=0.1, salt=1.0
    )
    assert len(selected) == pytest.approx(100, abs=20)
    assert len(set(selected)) == len(selected)
    assert set(selected) <= {f"t{i}" for i in range(1000)}


def test_in_memory_submitter_idempotent() -> None:
    submitter = InMemorySubmitter()
    profile = LoadProfile(
        tasks=20, rate_per_s=10.0, burst_rate_per_s=12.0, steady_s=2.0, ramp_s=1.0
    )
    plan = build_arrival_plan(profile)
    import asyncio

    stats = asyncio.run(submitter.submit_all(plan.tasks))
    assert stats.submitted == 20
    assert stats.failed == 0
    assert len(submitter.records) == 20
    stats_again = asyncio.run(submitter.submit_all(plan.tasks))
    assert stats_again.duplicates == 20
    assert len(submitter.records) == 20