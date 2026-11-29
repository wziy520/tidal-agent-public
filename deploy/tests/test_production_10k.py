"""P2: production 10k load-test planning, guards and cluster profile.

Everything here is offline: wave math, safety guards, plan JSON, YAML parsing.
No Kubernetes cluster is contacted and no 10k Job is ever created locally.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import PLATFORM_DIR, REPO_ROOT, SCRIPTS_DIR, read_yaml_all

sys.path.insert(0, str(SCRIPTS_DIR))

from loadgen.production import (
    AsyncRateLimiter,
    BucketState,
    ScaleGuard,
    plan_waves,
    production_metadata,
    refill_tokens,
    scale_guard_errors,
)

SCRIPT = SCRIPTS_DIR / "production_10k_loadtest.sh"
LOADTEST_DIR = REPO_ROOT / "deploy" / "kustomize" / "loadtest"
TEMPLATE = REPO_ROOT / "plans" / "reviews" / "scale-calibration-template.md"


def _guard(**overrides) -> ScaleGuard:
    values = {
        "jobs": 10_000,
        "production": True,
        "confirm_production": True,
        "node_count": 60,
        "min_nodes": 50,
        "force": False,
        "context": "loadtest-1",
        "allow_prod": False,
    }
    values.update(overrides)
    return ScaleGuard(**values)


def test_wave_plan_for_10k() -> None:
    plan = plan_waves(10_000, 1_000, submit_rate_per_s=100.0, concurrency=100)
    assert plan.wave_count == 10
    assert plan.waves[0] == plan.waves[0].__class__(0, 0, 1_000, 0.0)
    assert plan.waves[1].first == 1_000
    assert plan.waves[1].start_offset_s == pytest.approx(10.0)
    assert plan.waves[-1].first == 9_000
    assert plan.waves[-1].start_offset_s == pytest.approx(90.0)
    assert plan.estimated_submit_s == pytest.approx(100.0)
    assert plan.as_dict()["wave_count"] == 10
    with_pause = plan_waves(10_000, 1_000, submit_rate_per_s=100, wave_pause_s=5)
    assert with_pause.waves[1].start_offset_s == pytest.approx(15.0)
    assert with_pause.estimated_submit_s == pytest.approx(145.0)
    paced = plan_waves(10, 4, submit_rate_per_s=2)
    assert [wave.count for wave in paced.waves] == [4, 4, 2]
    assert paced.waves[-1].start_offset_s == pytest.approx(4.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"total": 0},
        {"total": 10, "wave_size": 0},
        {"total": 10, "submit_rate_per_s": -1},
        {"total": 10, "concurrency": 0},
        {"total": 10, "wave_pause_s": -1},
    ],
)
def test_wave_plan_rejects_invalid(kwargs) -> None:
    with pytest.raises(ValueError):
        plan_waves(**kwargs)


def test_local_10k_is_refused() -> None:
    errors = scale_guard_errors(_guard(production=False, confirm_production=False))
    assert any("outside --production" in error for error in errors)


def test_production_requires_confirmation_and_nodes() -> None:
    assert scale_guard_errors(_guard(confirm_production=False))
    assert any(
        "confirm-production" in error
        for error in scale_guard_errors(_guard(confirm_production=False))
    )
    node_errors = scale_guard_errors(_guard(node_count=10))
    assert any("schedulable nodes" in error for error in node_errors)
    assert scale_guard_errors(_guard(node_count=10, force=True)) == ()
    assert scale_guard_errors(_guard(context="prod-cn", allow_prod=False))
    assert scale_guard_errors(_guard(context="prod-cn", allow_prod=True)) == ()
    assert scale_guard_errors(_guard()) == ()
    assert scale_guard_errors(_guard(jobs=0))


def test_token_bucket_refill_is_pure() -> None:
    state = BucketState(tokens=0.0, updated_at=100.0)
    refilled = refill_tokens(state, now=102.5, rate_per_s=10, burst=25)
    assert refilled.tokens == pytest.approx(25.0)
    assert refilled.updated_at == 102.5
    assert state.tokens == 0.0  # original untouched
    with pytest.raises(ValueError):
        refill_tokens(state, now=1, rate_per_s=0, burst=1)


def test_async_rate_limiter_paces_submission() -> None:
    import asyncio

    async def run() -> float:
        limiter = AsyncRateLimiter(1_000.0, burst=1.0)
        assert await limiter.acquire() == 0.0
        return await limiter.acquire()

    assert asyncio.run(run()) >= 0.0


def test_production_metadata() -> None:
    plan = plan_waves(10_000, 1_000, submit_rate_per_s=100, concurrency=100)
    metadata = production_metadata(
        guard=_guard(),
        plan=plan,
        namespace="tidal-loadtest",
        kueue_queue="tidal-loadtest-lq",
        request_cpu="50m",
        request_memory="32Mi",
        image="busybox:1.36",
    )
    assert metadata["scale"] == "10k-production"
    assert metadata["jobs"] == 10_000
    assert metadata["waves"]["wave_count"] == 10
    assert metadata["namespace"] == "tidal-loadtest"


def _subprocess_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{SCRIPTS_DIR}:{PLATFORM_DIR}"
    env["HOME"] = str(tmp_path)
    env.pop("KUBECONFIG", None)
    return env


def test_loadgen_cli_refuses_local_10k_before_cluster_access(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "loadgen.cli",
            "--mode",
            "real",
            "--transport",
            "k8s",
            "--jobs",
            "10000",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(tmp_path),
    )
    assert result.returncode == 2
    assert "outside --production" in result.stderr
    # Guard fires before any kubeconfig/cluster lookup.
    assert "kube" not in result.stderr.lower() or "10k-scale" in result.stderr


def test_loadgen_cli_refuses_http_10k_without_production(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "loadgen.cli",
            "--mode",
            "real",
            "--context",
            "staging",
            "--token",
            "token",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(tmp_path),
    )
    assert result.returncode == 2
    assert "outside --production" in result.stderr


def test_loadgen_cli_refuses_production_without_confirmation(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "loadgen.cli",
            "--mode",
            "real",
            "--transport",
            "k8s",
            "--jobs",
            "10000",
            "--production",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(tmp_path),
    )
    assert result.returncode == 2
    assert "--confirm-production" in result.stderr


def test_loadgen_cli_refuses_prod_context_without_allow(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "loadgen.cli",
            "--mode",
            "real",
            "--transport",
            "k8s",
            "--jobs",
            "10000",
            "--production",
            "--confirm-production",
            "--kube-context",
            "prod-cn",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=_subprocess_env(tmp_path),
    )
    assert result.returncode == 2
    assert "--allow-prod" in result.stderr


def _run_script(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "kubectl"
    fake.write_text("#!/bin/sh\necho 'kubectl must not run in plan mode' >&2\nexit 99\n")
    fake.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(tmp_path),
        "PYTHON": sys.executable,
    }
    return subprocess.run(
        ["bash", str(SCRIPT), "--plan", "--report-dir", str(tmp_path), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )


def test_production_script_plan_is_offline(tmp_path: Path) -> None:
    result = _run_script(tmp_path)
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan["loadtest"] == "production-10k-real-jobs"
    assert plan["execution"] == "plan"
    assert plan["job"]["count"] == 10_000
    assert plan["job"]["kueue_suspended"] is True
    assert plan["cluster"]["running_cap_jobs"] == 1_000
    assert plan["cluster"]["queued_backlog_jobs"] == 9_000
    assert plan["waves"]["wave_count"] == 10
    assert plan["guards"]["local_execution_allowed"] is False
    assert plan["capacityReport"]["template"] == (
        "plans/reviews/scale-calibration-template.md"
    )
    assert "10k Jobs overloaded" in plan["guards"]["reason"]
    assert [phase["name"] for phase in plan["phases"]] == [
        "preflight",
        "submit-10k-suspended",
        "kueue-admit-and-run",
        "collect-control-plane-evidence",
    ]
    written = next(tmp_path.glob("production-10k-*-plan.json"))
    assert json.loads(written.read_text(encoding="utf-8"))["job"]["count"] == 10_000


def test_production_script_self_test_and_execute_guard(tmp_path: Path) -> None:
    self_test = subprocess.run(
        ["bash", str(SCRIPT), "--self-test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert self_test.returncode == 0, self_test.stderr
    assert "SELFTEST OK" in self_test.stdout
    execute = subprocess.run(
        ["bash", str(SCRIPT), "--execute", "--jobs", "10000"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert execute.returncode != 0
    assert "--confirm-production" in execute.stderr


def test_loadtest_cluster_profile_manifests() -> None:
    docs = read_yaml_all(LOADTEST_DIR / "kubeadm-config-10k.yaml")
    assert [doc["kind"] for doc in docs] == ["ClusterConfiguration", "KubeletConfiguration"]
    cluster = docs[0]
    assert cluster["apiServer"]["extraArgs"]["max-requests-inflight"] == "3000"
    assert cluster["apiServer"]["extraArgs"]["watch-cache-sizes"] == "pods#5000,jobs#2000"
    assert cluster["controllerManager"]["extraArgs"]["concurrent-job-syncs"] == "50"
    assert cluster["etcd"]["local"]["extraArgs"]["quota-backend-bytes"] == "8589934592"
    kubelet = docs[1]
    assert kubelet["maxPods"] == 110
    assert kubelet["nodeStatusUpdateFrequency"] == "30s"
    assert kubelet["systemReserved"]["cpu"] == "4"

    queue_docs = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in read_yaml_all(LOADTEST_DIR / "loadtest-queues.yaml")
    }
    cq = queue_docs[("ClusterQueue", "tidal-loadtest-cq")]
    resources = {
        item["name"]: item["nominalQuota"]
        for item in cq["spec"]["resourceGroups"][0]["flavors"][0]["resources"]
    }
    assert resources == {"cpu": "50", "memory": "48Gi", "pods": "1200"}
    assert ("LocalQueue", "tidal-loadtest-lq") in queue_docs
    assert queue_docs[("LocalQueue", "tidal-loadtest-lq")]["spec"]["clusterQueue"] == (
        "tidal-loadtest-cq"
    )


def test_capacity_template_has_five_questions_and_honest_boundary() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    for question in (
        "apiserver 100 Pod/s",
        "Job 状态回写",
        "TPOT",
        "etcd fsync",
        "Kueue 准入",
    ):
        assert question in text
    assert "未填写 = 未执行" in text
    assert "16 GB 开发机不能承载" in text
    assert "不得把 1000+600" in text
    assert "☐ PASS ☐ FAIL" in text


def test_production_scenario_is_registered() -> None:
    from loadgen.cli import load_scenario_profile

    profile = load_scenario_profile("10k-prod-real")
    assert profile.tasks == 10_000
    assert profile.max_running == 1_000
    assert profile.initial_backlog == 10_000


def test_cli_production_flags_default_to_safe_values() -> None:
    from loadgen.cli import parse_args

    args = parse_args(["--mode", "real", "--transport", "k8s"])
    assert args.production is False
    assert args.confirm_production is False
    assert args.min_nodes == 50
    assert args.submit_rate == 0.0
    assert args.wave_cleanup == "auto"
    paced = parse_args(
        [
            "--mode",
            "real",
            "--transport",
            "k8s",
            "--jobs",
            "10000",
            "--production",
            "--confirm-production",
            "--submit-rate",
            "100",
            "--wave-cleanup",
            "never",
        ]
    )
    assert paced.jobs == 10_000
    assert paced.production and paced.confirm_production
    assert paced.submit_rate == 100.0
    assert paced.wave_cleanup == "never"


def test_production_script_is_executable() -> None:
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111
    text = SCRIPT.read_text(encoding="utf-8")
    assert "--confirm-production" in text
    assert "wave-cleanup never" in text
    assert "never run this on the 16 gb development host" in text.lower()