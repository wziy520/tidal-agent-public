"""Capacity report rendering (T-LOAD-04): Markdown + machine-readable JSON."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loadgen.model import ArrivalPlan, LoadProfile
from loadgen.sim import SimulationResult

TTFT_TARGET = 10.0
TTFT_P99_TARGET = 30.0
RECOVERY_TARGET = 0.99
INJECTION_TARGET = 5.1


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile; empty input or q outside (0, 100] is an error."""

    if not values:
        raise ValueError("percentile requires at least one value")
    if not 0 < q <= 100:
        raise ValueError("q must be in (0, 100]")
    ordered = sorted(float(value) for value in values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True)
class CheckResult:
    name: str
    target: str
    actual: str
    passed: bool


@dataclass(frozen=True)
class QuestionAnswer:
    question: str
    answer: str


@dataclass(frozen=True)
class CapacityReport:
    scenario: str
    mode: str
    seed: int
    digest: str
    submitted: int
    generated_at: str
    metrics: tuple[tuple[str, float], ...]
    checks: tuple[CheckResult, ...]
    questions: tuple[QuestionAnswer, ...]
    reproduction: str

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    def metric(self, name: str) -> float:
        for key, value in self.metrics:
            if key == name:
                return value
        raise KeyError(name)


def _seconds(value: float) -> str:
    return f"{value:.2f}s"


def _check(name: str, target: str, actual: str, passed: bool) -> CheckResult:
    return CheckResult(name=name, target=target, actual=actual, passed=passed)


FIVE_QUESTIONS: tuple[str, ...] = (
    "apiserver 100 Pod/s 的 p99？",
    "Job 状态回写 p95？",
    "BE 压制后 TPOT 劣化？",
    "etcd fsync p99？",
    "Kueue 准入 p99？",
)


def build_report(
    *,
    scenario: str,
    profile: LoadProfile,
    plan: ArrivalPlan,
    result: SimulationResult,
    mode: str = "fake",
    generated_at: str | None = None,
) -> CapacityReport:
    latencies = result.scheduling_latencies
    p50 = percentile(latencies, 50) if latencies else 0.0
    p95 = percentile(latencies, 95) if latencies else 0.0
    p99 = percentile(latencies, 99) if latencies else 0.0
    recovery_p95 = (
        percentile(result.recovery_latencies, 95)
        if result.recovery_latencies
        else 0.0
    )
    lost = len(result.reconcile.missing)
    duplicates = len(result.reconcile.duplicates) + result.duplicate_jobs
    injection_peak = max(profile.burst_rate_per_s, plan.measured_burst_peak_per_s)
    recovery_rate = result.recovery_rate

    checks = (
        _check("调度延迟 p95", "<10s", _seconds(p95), p95 < TTFT_TARGET),
        _check("调度延迟 p99", "<30s", _seconds(p99), p99 < TTFT_P99_TARGET),
        _check("注入峰值", ">=5.1/s", f"{injection_peak:.2f}/s", injection_peak >= INJECTION_TARGET),
        _check("丢失任务", "0", str(lost), lost == 0),
        _check("重复执行", "0", str(duplicates), duplicates == 0),
        _check("抢占恢复率", ">=99%", f"{recovery_rate:.4f}", recovery_rate >= RECOVERY_TARGET),
        _check("恢复耗时 p95", "<120s", _seconds(recovery_p95), recovery_p95 < 120.0),
        _check("对账平衡", "balanced", str(result.reconcile.balanced), result.reconcile.balanced),
    )
    metrics = (
        ("scheduling_latency_p50_s", round(p50, 4)),
        ("scheduling_latency_p95_s", round(p95, 4)),
        ("scheduling_latency_p99_s", round(p99, 4)),
        ("injection_peak_per_s", round(injection_peak, 4)),
        ("lost_tasks", float(lost)),
        ("duplicate_jobs", float(duplicates)),
        ("recovery_rate", round(recovery_rate, 6)),
        ("recovery_p95_s", round(recovery_p95, 4)),
        ("preemptions", float(result.preemptions)),
        ("resumes", float(result.resumes)),
        ("retries", float(result.retries)),
        ("max_queue_depth", float(result.max_queue_depth)),
        ("max_running", float(result.max_running)),
        ("simulated_duration_s", round(result.duration_s, 2)),
        ("submitted", float(result.submitted)),
    )
    fake_note = "N/A（fake 模式不覆盖；真实集群模式采集）"
    questions = (
        QuestionAnswer(FIVE_QUESTIONS[0], fake_note if mode == "fake" else "见控制面采集表"),
        QuestionAnswer(FIVE_QUESTIONS[1], fake_note if mode == "fake" else "见控制面采集表"),
        QuestionAnswer(FIVE_QUESTIONS[2], fake_note if mode == "fake" else "对比压测前后 TPOT p99"),
        QuestionAnswer(FIVE_QUESTIONS[3], fake_note if mode == "fake" else "见控制面采集表"),
        QuestionAnswer(
            FIVE_QUESTIONS[4],
            (
                f"fake 模式以模拟准入代替：调度 p95={p95:.2f}s；Kueue 未安装"
                if mode == "fake"
                else "见控制面采集表"
            ),
        ),
    )
    stamp = generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return CapacityReport(
        scenario=scenario,
        mode=mode,
        seed=profile.seed,
        digest=plan.digest,
        submitted=result.submitted,
        generated_at=stamp,
        metrics=metrics,
        checks=checks,
        questions=questions,
        reproduction=(
            f"python -m loadgen.cli --mode {mode} --scenario {scenario} "
            f"--seed {profile.seed} --report-dir reports"
        ),
    )


def render_markdown(report: CapacityReport) -> str:
    verdict = "PASS" if report.passed else "FAIL"
    lines: list[str] = [
        f"# TidalAgent 容量报告：{report.scenario}",
        "",
        f"- 时间：{report.generated_at}",
        f"- 模式：{report.mode}",
        f"- seed={report.seed}",
        f"- 到达表摘要：{report.digest}",
        f"- 提交任务数：{report.submitted}",
        "",
        "## 1. 结论",
        "",
        f"**{verdict}** — {'所有验收门槛通过' if report.passed else '存在未达标项，见下表'}。",
        "",
        "## 2. 核心指标",
        "",
        "| 指标 | 目标 | 实测 | 判定 |",
        "|---|---|---|---|",
    ]
    for check in report.checks:
        lines.append(
            f"| {check.name} | {check.target} | {check.actual} | "
            f"{'PASS' if check.passed else 'FAIL'} |"
        )
    lines.extend(
        [
            "",
            "## 3. 控制面",
            "",
            "| 指标 | 实测 | 说明 |",
            "|---|---|---|",
            f"| 调度周期 p95 | {_seconds(report.metric('scheduling_latency_p95_s'))} | fake 准入模拟 |",
            f"| 模拟运行峰值 | {report.metric('max_running'):.0f} | max_running |",
            f"| 模拟排队峰值 | {report.metric('max_queue_depth'):.0f} | QUEUED |",
            f"| apiserver p99 / etcd fsync p99 | N/A | {report.mode} 模式未采集 |",
            "",
            "## 4. 数据面与干扰",
            "",
            "| 指标 | 实测 | 说明 |",
            "|---|---|---|",
            f"| 抢占次数 | {report.metric('preemptions'):.0f} | 注入 drain/preempt |",
            f"| 恢复次数 | {report.metric('resumes'):.0f} | checkpoint 恢复 |",
            f"| 恢复 p95 | {_seconds(report.metric('recovery_p95_s'))} | <120s |",
            "| TPOT 劣化 | N/A | 真实集群模式对比基线 |",
            "",
            "## 5. 瓶颈与建议",
            "",
        ]
    )
    for index, item in enumerate(report.questions, start=1):
        lines.append(f"{index}. **{item.question}** {item.answer}")
    lines.extend(
        [
            "",
            "## 6. 复现",
            "",
            "```bash",
            f"cd scripts && {report.reproduction}",
            "```",
            "",
            f"seed 与到达表摘要：`{report.seed}` / `{report.digest}`。",
            "",
        ]
    )
    return "\n".join(lines)


def report_to_dict(report: CapacityReport) -> dict[str, object]:
    return {
        "scenario": report.scenario,
        "mode": report.mode,
        "seed": report.seed,
        "digest": report.digest,
        "submitted": report.submitted,
        "generated_at": report.generated_at,
        "result": "PASS" if report.passed else "FAIL",
        "metrics": dict(report.metrics),
        "checks": [
            {
                "name": check.name,
                "target": check.target,
                "actual": check.actual,
                "passed": check.passed,
            }
            for check in report.checks
        ],
        "questions": [
            {"question": item.question, "answer": item.answer}
            for item in report.questions
        ],
        "reproduction": report.reproduction,
    }


def write_reports(
    report: CapacityReport, directory: Path | str = Path("reports")
) -> tuple[Path, Path]:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    stamp = report.generated_at.replace(":", "").replace("-", "")
    base = f"loadgen-{report.scenario}-{stamp}"
    markdown_path = target / f"{base}.md"
    json_path = target / f"{base}.json"
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    json_path.write_text(
        json.dumps(report_to_dict(report), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return markdown_path, json_path


def iter_counts(result: SimulationResult) -> Iterable[tuple[str, int]]:
    return result.reconcile.counts