"""Real Kubernetes Job load driver (``loadgen --mode real --transport k8s``).

Unlike the HTTP submitter, this driver creates real ``batch/v1`` Jobs and
measures what the cluster actually did: API submission latency, Pod scheduling
latency (PodScheduled condition), container start latency, Job completion,
lost/duplicate Jobs, and scheduler preemption recovery using PriorityClasses.

It is intentionally independent of the simulated ledger: the fake-first 20k
run covers queue/admission semantics, this driver covers real control-plane and
kubelet throughput on a kind cluster.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loadgen.k8s_manifests import (
    HIGH_PRIORITY,
    LOW_PRIORITY,
    PHASE_LABEL,
    RUN_LABEL,
    build_job_manifest,
)
from loadgen.k8s_models import (
    NodeInfo,
    PhaseStats,
    PreemptionStats,
    collect_nodes,
    pod_distribution,
)
from loadgen.k8s_units import seconds_between
from loadgen.model import LoadProfile
from loadgen.production import (
    AsyncRateLimiter,
    ScaleGuard,
    plan_waves,
    production_metadata,
    scale_guard_errors,
)
from loadgen.report import percentile

logger = logging.getLogger(__name__)

_seconds_between = seconds_between


async def _load_apis(context: str) -> tuple[Any, Any, Any, Any, Any]:
    from kubernetes_asyncio import client, config

    if context:
        await config.load_kube_config(context=context)
    else:
        try:
            config.load_incluster_config()
        except Exception:  # noqa: BLE001 - fall back to a local kubeconfig
            await config.load_kube_config()
    api_client = client.ApiClient()
    return (
        api_client,
        client.BatchV1Api(api_client),
        client.CoreV1Api(api_client),
        client.SchedulingV1Api(api_client),
        client.CustomObjectsApi(api_client),
    )


async def _ensure_namespace(core: Any, namespace: str) -> None:
    from kubernetes_asyncio.client.exceptions import ApiException

    body = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": namespace, "labels": {"app.kubernetes.io/part-of": "tidal-loadgen"}},
    }
    try:
        await core.create_namespace(body)
    except ApiException as exc:
        if exc.status != 409:
            raise


async def _ensure_priority_class(scheduling: Any, name: str, value: int, description: str) -> None:
    from kubernetes_asyncio.client.exceptions import ApiException

    body = {
        "apiVersion": "scheduling.k8s.io/v1",
        "kind": "PriorityClass",
        "metadata": {"name": name},
        "value": value,
        "globalDefault": False,
        "description": description,
    }
    try:
        await scheduling.create_priority_class(body)
    except ApiException as exc:
        if exc.status != 409:
            raise


async def _list_all(list_fn: Any, namespace: str, selector: str) -> list[Any]:
    from kubernetes_asyncio.client.exceptions import ApiException

    items: list[Any] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"label_selector": selector, "limit": 500}
        if token:
            kwargs["_continue"] = token
        for attempt in range(6):
            try:
                response = await list_fn(namespace, **kwargs)
                break
            except ApiException as exc:
                # etcd/apiserver can briefly time out when the node is saturated
                # by hundreds of Pod creations; retry transient failures.
                if exc.status in {429, 500, 502, 503, 504} and attempt < 5:
                    await asyncio.sleep(0.5 * 2**attempt)
                    continue
                raise
        items.extend(response.items)
        token = getattr(response.metadata, "_continue", None)
        if not token:
            return items


async def _submit_jobs(
    batch: Any,
    manifests: list[dict[str, Any]],
    concurrency: int,
    rate_limiter: AsyncRateLimiter | None = None,
) -> tuple[int, int, list[str], list[float]]:
    from kubernetes_asyncio.client.exceptions import ApiException

    semaphore = asyncio.Semaphore(concurrency)
    created = 0
    duplicates = 0
    errors: list[str] = []
    latencies: list[float] = []

    async def submit(manifest: dict[str, Any]) -> None:
        nonlocal created, duplicates
        if rate_limiter is not None:
            await rate_limiter.acquire()
        async with semaphore:
            start = time.perf_counter()
            for attempt in range(4):
                try:
                    await batch.create_namespaced_job(
                        manifest["metadata"]["namespace"], manifest
                    )
                    latencies.append(time.perf_counter() - start)
                    created += 1
                    return
                except ApiException as exc:
                    if exc.status == 409:
                        duplicates += 1
                        return
                    if exc.status in {429, 500, 502, 503, 504} and attempt < 3:
                        await asyncio.sleep(0.2 * 2**attempt)
                        continue
                    errors.append(f"HTTP {exc.status}: {exc.reason}")
                    return
                except Exception as exc:  # noqa: BLE001 - report instead of aborting
                    errors.append(f"{type(exc).__name__}: {exc}")
                    return

    await asyncio.gather(*(submit(manifest) for manifest in manifests))
    return created, duplicates, errors, latencies


async def _wait_jobs(
    batch: Any,
    namespace: str,
    selector: str,
    expected: int,
    timeout_s: float,
) -> list[Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        jobs = await _list_all(batch.list_namespaced_job, namespace, selector)
        terminal = sum(
            1
            for job in jobs
            if (job.status.succeeded or 0) >= 1 or _job_failed(job)
        )
        if terminal >= expected:
            return jobs
        if time.monotonic() > deadline:
            return jobs
        await asyncio.sleep(2.0)


async def _delete_and_wait(
    batch: Any,
    core: Any,
    namespace: str,
    selector: str,
    timeout_s: float = 180.0,
) -> None:
    """Delete a completed phase so its Pods free maxPods for the next phase."""

    from kubernetes_asyncio.client.exceptions import ApiException

    for attempt in range(6):
        try:
            await batch.delete_collection_namespaced_job(
                namespace, label_selector=selector, propagation_policy="Background"
            )
            break
        except ApiException as exc:
            if exc.status in {429, 500, 502, 503, 504} and attempt < 5:
                await asyncio.sleep(0.5 * 2**attempt)
                continue
            raise
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        jobs = await _list_all(batch.list_namespaced_job, namespace, selector)
        pods = await _list_all(core.list_namespaced_pod, namespace, selector)
        if not jobs and not pods:
            return
        await asyncio.sleep(2.0)


def _pod_timings(pod: Any) -> tuple[float | None, float | None]:
    created = pod.metadata.creation_timestamp
    scheduled = None
    for condition in pod.status.conditions or []:
        if condition.type == "PodScheduled" and condition.status == "True":
            scheduled = condition.last_transition_time
            break
    return _seconds_between(scheduled, created), _seconds_between(pod.status.start_time, created)


def _job_p99(values: list[float]) -> float | None:
    return percentile(values, 99) if values else None


def _job_failed(job: Any) -> bool:
    for condition in job.status.conditions or []:
        if condition.type == "Failed" and condition.status == "True":
            return True
    return False


def _stats_from_snapshot(
    jobs: list[Any],
    pods: list[Any],
    *,
    submitted: int,
    duplicates: int,
    errors: list[str],
    submit_latencies: list[float],
    wall_seconds: float,
) -> PhaseStats:
    job_by_name = {job.metadata.name: job for job in jobs}
    scheduling: list[float] = []
    starts: list[float] = []
    completions: list[float] = []
    succeeded = 0
    failed = 0
    pod_retries = 0
    for job in jobs:
        if (job.status.succeeded or 0) >= 1:
            succeeded += 1
        if _job_failed(job):
            failed += 1
        pod_retries += job.status.failed or 0
    for pod in pods:
        if pod.status.phase != "Succeeded":
            continue
        job_name = (pod.metadata.labels or {}).get("job-name")
        job = job_by_name.get(job_name)
        if job is None:
            continue
        scheduled, started = _pod_timings(pod)
        if scheduled is not None:
            scheduling.append(scheduled)
        if started is not None:
            starts.append(started)
        if job.status.completion_time and job.metadata.creation_timestamp:
            completions.append(
                (job.status.completion_time - job.metadata.creation_timestamp).total_seconds()
            )
    lost = max(0, submitted - (succeeded + failed))
    return PhaseStats(
        jobs_submitted=submitted,
        jobs_observed=len(jobs),
        jobs_succeeded=succeeded,
        jobs_failed=failed,
        jobs_lost=lost,
        duplicates=duplicates,
        pods_scheduled=len(scheduling),
        scheduling_p50_s=percentile(scheduling, 50) if scheduling else None,
        scheduling_p95_s=percentile(scheduling, 95) if scheduling else None,
        scheduling_p99_s=_job_p99(scheduling),
        start_p50_s=percentile(starts, 50) if starts else None,
        start_p95_s=percentile(starts, 95) if starts else None,
        start_p99_s=_job_p99(starts),
        completion_p50_s=percentile(completions, 50) if completions else None,
        completion_p95_s=percentile(completions, 95) if completions else None,
        completion_p99_s=_job_p99(completions),
        submit_p50_s=percentile(submit_latencies, 50) if submit_latencies else None,
        submit_p95_s=percentile(submit_latencies, 95) if submit_latencies else None,
        submit_p99_s=_job_p99(submit_latencies),
        pod_retries=pod_retries,
        wall_seconds=wall_seconds,
        submit_errors=tuple(errors[:10]),
    )


async def _run_preemption(
    *,
    args: argparse.Namespace,
    batch: Any,
    core: Any,
    run_id: str,
    concurrency: int,
) -> PreemptionStats:
    low_selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}=preempt-low"
    high_selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}=preempt-high"
    low_manifests = [
        build_job_manifest(
            name=f"lg-{run_id}-lo-{index:04d}",
            namespace=args.namespace,
            run_id=run_id,
            phase="preempt-low",
            index=index,
            image=args.image,
            duration_s=args.preempt_duration_s,
            priority_class=LOW_PRIORITY,
            request_cpu=args.preempt_cpu,
            request_memory=args.preempt_memory,
            backoff_limit=10,
        )
        for index in range(args.preempt_low)
    ]
    high_manifests = [
        build_job_manifest(
            name=f"lg-{run_id}-hi-{index:04d}",
            namespace=args.namespace,
            run_id=run_id,
            phase="preempt-high",
            index=index,
            image=args.image,
            duration_s=args.job_duration_s,
            priority_class=HIGH_PRIORITY,
            request_cpu=args.preempt_cpu,
            request_memory=args.preempt_memory,
            backoff_limit=0,
        )
        for index in range(args.preempt_high)
    ]
    await _submit_jobs(batch, low_manifests, concurrency)

    running_before = 0
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        pods = await _list_all(core.list_namespaced_pod, args.namespace, low_selector)
        running_before = sum(1 for pod in pods if pod.status.phase == "Running")
        if running_before >= max(1, int(args.preempt_low * 0.8)):
            break
        await asyncio.sleep(2.0)
    pods_before = await _list_all(core.list_namespaced_pod, args.namespace, low_selector)
    uids_before = {pod.metadata.uid for pod in pods_before}

    high_submit_at = time.monotonic()
    high_submit_wall = datetime.now(UTC)
    await _submit_jobs(batch, high_manifests, concurrency)
    high_jobs = await _wait_jobs(
        batch, args.namespace, high_selector, args.preempt_high, args.preempt_timeout_s
    )
    high_completion = time.monotonic() - high_submit_at

    pods_after = await _list_all(core.list_namespaced_pod, args.namespace, low_selector)
    uids_after = {pod.metadata.uid for pod in pods_after}
    disrupted = len(uids_before - uids_after)

    low_jobs = await _wait_jobs(
        batch,
        args.namespace,
        low_selector,
        args.preempt_low,
        args.preempt_duration_s + args.preempt_timeout_s,
    )
    low_succeeded = sum(1 for job in low_jobs if (job.status.succeeded or 0) >= 1)
    low_failed = sum(1 for job in low_jobs if _job_failed(job))
    completions = [
        job.status.completion_time
        for job in low_jobs
        if job.status.completion_time is not None
    ]
    recovery_seconds = None
    if completions:
        recovery_seconds = (max(completions) - high_submit_wall).total_seconds()
    high_succeeded = sum(1 for job in high_jobs if (job.status.succeeded or 0) >= 1)
    recovery_rate = low_succeeded / args.preempt_low if args.preempt_low else 1.0
    return PreemptionStats(
        low_jobs=args.preempt_low,
        high_jobs=args.preempt_high,
        low_running_before=running_before,
        disrupted_pods=disrupted,
        high_succeeded=high_succeeded,
        low_succeeded=low_succeeded,
        low_failed=low_failed,
        high_completion_seconds=round(high_completion, 3),
        low_recovery_seconds=round(recovery_seconds, 3) if recovery_seconds is not None else None,
        recovery_rate=recovery_rate,
        triggered=disrupted > 0,
    )


def _render_markdown(
    *,
    profile: LoadProfile,
    args: argparse.Namespace,
    stats: PhaseStats,
    preemption: PreemptionStats | None,
    node_cpu: float | None,
    node_memory_mi: float | None,
    checks: dict[str, bool],
    started_at: str,
    finished_at: str,
    inventory: list[NodeInfo],
    distribution: dict[str, dict[str, int]],
    kueue_scale: dict[str, Any] | None,
    kueue_suite: dict[str, Any] | None,
) -> str:
    def row(latencies: dict[str, float | None]) -> str:
        def fmt(value: float | None) -> str:
            return f"{value:.3f}" if value is not None else "N/A"

        return f"{fmt(latencies['p50'])} / {fmt(latencies['p95'])} / {fmt(latencies['p99'])}"

    lines = [
        "# TidalAgent real Kubernetes load report",
        "",
        f"- Started: {started_at}",
        f"- Finished: {finished_at}",
        f"- Context: `{args.kube_context or 'current'}` namespace `{args.namespace}`",
        f"- Image: `{args.image}`; pod duration {args.job_duration_s}s; submit concurrency {args.concurrency}",
        (
            f"- Aggregate allocatable: CPU {node_cpu if node_cpu is not None else 'N/A'}, memory "
            f"{node_memory_mi if node_memory_mi is not None else 'N/A'} MiB across "
            f"{len([node for node in inventory if node.schedulable])} schedulable nodes"
        ),
        f"- Kueue LocalQueue: `{args.kueue_queue or 'not used'}`",
        (
            f"- Scenario `{args.scenario}` seed `{profile.seed}`; jobs requested "
            f"{args.jobs or profile.tasks}; wave size "
            f"{args.batch_size if args.batch_size > 0 else 'all at once'}"
        ),
        "",
        "## Cluster topology",
        "",
        "| Node | Role | CPU allocatable | Memory MiB | maxPods | Pool | GPU sim | Headroom |",
        "|---|---|---:|---:|---:|---|---:|---:|",
    ]
    for node in inventory:
        lines.append(
            f"| {node.name} | {node.role} | {node.cpu_cores} | {node.memory_mi} | "
            f"{node.max_pods} | {node.pool or '-'} | {node.gpu_sim} | {node.cpu_headroom or '-'} |"
        )
    lines.extend(
        [
            "",
            "## Scale phase",
            "",
            "| Metric | Value |",
            "|---|---:|",
            f"| Jobs submitted / observed | {stats.jobs_submitted} / {stats.jobs_observed} |",
            f"| Jobs succeeded / failed / lost | {stats.jobs_succeeded} / {stats.jobs_failed} / {stats.jobs_lost} |",
            f"| Pod retries (transient kubelet/CRI errors) | {stats.pod_retries} |",
            f"| Duplicate responses | {stats.duplicates} |",
            f"| Wall time | {stats.wall_seconds:.2f}s |",
            "",
            "| Latency | p50 / p95 / p99 (s) |",
            "|---|---:|",
            f"| API submit | {row(stats.as_dict()['submit_latency_s'])} |",
            f"| Pod scheduled (PodScheduled) | {row(stats.as_dict()['scheduling_latency_s'])} |",
            f"| Pod started | {row(stats.as_dict()['start_latency_s'])} |",
            f"| Job completed | {row(stats.as_dict()['completion_latency_s'])} |",
            "",
            "## Per-node pod distribution",
            "",
            "| Node | Observed Pods | Succeeded Pods |",
            "|---|---:|---:|",
        ]
    )
    for node_name, counts in sorted(distribution.items()):
        lines.append(
            f"| {node_name} | {counts['observed']} | {counts['succeeded']} |"
        )
    lines.extend(["", "## Kueue scale phase", ""])
    if kueue_scale is None:
        lines.append("Not run (pass `--kueue-queue` to enable suspended Kueue Jobs).")
    else:
        latency = kueue_scale["admission_latency_s"]
        lines.extend(
            [
                "| Metric | Value |",
                "|---|---:|",
                f"| Admitted peak | {kueue_scale['admitted_peak']} |",
                f"| Pending peak | {kueue_scale['pending_peak']} |",
                f"| Admitted CPU peak | {kueue_scale['admitted_cpu_peak']} |",
                f"| Evictions | {kueue_scale['evictions']} |",
                (
                    "| Admission latency p50 / p95 / p99 | "
                    f"{latency['p50']} / {latency['p95']} / {latency['p99']} s |"
                ),
            ]
        )
    lines.extend(["", "## Kueue verification suite", ""])
    if kueue_suite is None:
        lines.append("Not run (pass `--kueue-suite` with the phase counts).")
    else:
        phases = kueue_suite.get("phases", {})
        if not phases:
            lines.append("No Kueue phases configured.")
        for phase_name, phase in phases.items():
            lines.extend([f"### {phase_name}", "", "| Metric | Value |", "|---|---:|"])
            for key, value in phase.items():
                if key in {"reasons", "passed", "admission_latency_s", "admission_latency"}:
                    continue
                lines.append(f"| {key} | {value} |")
            latency = phase.get("admission_latency_s") or phase.get("admission_latency")
            if latency:
                lines.append(
                    "| admission p50 / p95 / p99 | "
                    f"{latency.get('p50')} / {latency.get('p95')} / "
                    f"{latency.get('p99')} s |"
                )
            lines.append(f"| passed | {phase.get('passed')} |")
            if phase.get("reasons"):
                lines.append(f"| reasons | {'; '.join(phase['reasons'])} |")
            lines.append("")
    lines.extend(["", "## Preemption phase", ""])
    if preemption is None:
        lines.append("Not run (pass `--preempt-low`/`--preempt-high` to enable).")
    else:
        lines.extend(
            [
                "| Metric | Value |",
                "|---|---:|",
                f"| Low-priority jobs running before | {preemption.low_running_before} |",
                f"| Disrupted (preempted) low pods | {preemption.disrupted_pods} |",
                f"| High-priority jobs succeeded | {preemption.high_succeeded} / {preemption.high_jobs} |",
                f"| Low-priority jobs succeeded | {preemption.low_succeeded} / {preemption.low_jobs} |",
                f"| Low-priority recovery rate | {preemption.recovery_rate:.4f} |",
                f"| High completion | {preemption.high_completion_seconds}s |",
                f"| Low recovery | {preemption.low_recovery_seconds}s |",
                f"| Preemption triggered | {preemption.triggered} |",
            ]
        )
    lines.extend(["", "## Checks", "", "| Check | Result |", "|---|---|"])
    for name, passed in checks.items():
        lines.append(f"| {name} | {'PASS' if passed else 'FAIL'} |")
    lines.extend(
        [
            "",
            "Notes:",
            (
                "- These are real Jobs/Pods on the multi-node kind cluster; the "
                f"schedulable nodes expose {node_cpu if node_cpu is not None else 'N/A'} "
                f"allocatable CPU and {node_memory_mi if node_memory_mi is not None else 'N/A'} MiB "
                "memory in aggregate. Concurrency is bounded by node maxPods and the "
                "kind host, so the run documents wave sizes rather than claiming all "
                "requested Pods ran at once."
            ),
            (
                "- Jobs with a Kueue queue label start suspended; admission latency is "
                "measured on the Kueue Workload Admitted condition, not on PodScheduled."
            ),
            (
                "- The fake-first 20k simulation remains the evidence for queue/admission "
                "semantics; this report is the real control-plane/kubelet/Kueue cross-check."
            ),
            "",
        ]
    )
    return "\n".join(lines)


async def run_k8s_real(profile: LoadProfile, args: argparse.Namespace) -> int:
    started_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = datetime.now(UTC).strftime("%Y%m%dt%H%M%Sz").lower()
    if args.kueue_suite and not args.kueue_queue:
        print(
            "[loadgen] --kueue-suite requires --kueue-queue (LocalQueue name)",
            file=sys.stderr,
        )
        return 2
    jobs_requested = args.jobs or profile.tasks
    guard = ScaleGuard(
        jobs=jobs_requested,
        production=bool(args.production),
        confirm_production=bool(args.confirm_production),
        node_count=None,
        min_nodes=args.min_nodes,
        force=bool(args.force),
        context=args.kube_context or args.context,
        allow_prod=bool(args.allow_prod),
    )
    guard_errors = scale_guard_errors(guard)
    if guard_errors:
        for error in guard_errors:
            print(f"[loadgen] {error}", file=sys.stderr)
        return 2
    api_client, batch, core, scheduling, custom = await _load_apis(args.kube_context)
    from loadgen.kueue_verify import KubeAPIs

    apis = KubeAPIs(
        api_client=api_client,
        batch=batch,
        core=core,
        custom=custom,
        scheduling=scheduling,
    )
    try:
        await _ensure_namespace(core, args.namespace)
        await _ensure_priority_class(
            scheduling, LOW_PRIORITY, 0, "TidalAgent loadgen low-priority victims"
        )
        await _ensure_priority_class(
            scheduling, HIGH_PRIORITY, 1000, "TidalAgent loadgen high-priority preemptors"
        )
        nodes = (await core.list_node()).items
        inventory = collect_nodes(nodes)
        schedulable = [node for node in inventory if node.schedulable]
        node_cpu = (
            sum(node.cpu_cores or 0.0 for node in schedulable) if schedulable else None
        )
        node_memory_mi = (
            sum(node.memory_mi or 0.0 for node in schedulable) if schedulable else None
        )
        queue_name = args.kueue_queue or None
        node_guard = ScaleGuard(
            jobs=jobs_requested,
            production=bool(args.production),
            confirm_production=bool(args.confirm_production),
            node_count=len(schedulable),
            min_nodes=args.min_nodes,
            force=bool(args.force),
            context=args.kube_context or args.context,
            allow_prod=bool(args.allow_prod),
        )
        node_errors = scale_guard_errors(node_guard)
        if node_errors:
            for error in node_errors:
                print(f"[loadgen] {error}", file=sys.stderr)
            return 2

        selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}=scale"
        batch_size = args.batch_size if args.batch_size > 0 else jobs_requested
        wave_plan = plan_waves(
            jobs_requested,
            batch_size,
            submit_rate_per_s=args.submit_rate,
            concurrency=args.concurrency,
            wave_pause_s=args.wave_pause_s,
        )
        rate_limiter = (
            AsyncRateLimiter(args.submit_rate, burst=max(1.0, args.concurrency))
            if args.submit_rate > 0
            else None
        )
        collected_jobs: list[Any] = []
        collected_pods: list[Any] = []
        created_total = 0
        duplicates_total = 0
        errors: list[str] = []
        submit_latencies: list[float] = []
        kueue_scale: dict[str, Any] | None = None
        all_job_names: set[str] = set()
        # Production mode submits every wave first and waits once: waiting per
        # wave would cap the measured Kueue backlog at one wave (~1k), never
        # reaching the intended ~9k pending Jobs.
        defer_wait = bool(args.production)
        phase_start = time.monotonic()
        for start in range(0, jobs_requested, batch_size):
            count = min(batch_size, jobs_requested - start)
            manifests = [
                build_job_manifest(
                    name=f"lg-{run_id}-{start + offset:04d}",
                    namespace=args.namespace,
                    run_id=run_id,
                    phase="scale",
                    index=start + offset,
                    image=args.image,
                    duration_s=args.job_duration_s,
                    priority_class=LOW_PRIORITY,
                    request_cpu=args.request_cpu,
                    request_memory=args.request_memory,
                    backoff_limit=args.scale_backoff_limit,
                    queue_name=queue_name,
                )
                for offset in range(count)
            ]
            batch_names = {manifest["metadata"]["name"] for manifest in manifests}
            created, duplicates, batch_errors, batch_latencies = await _submit_jobs(
                batch, manifests, args.concurrency, rate_limiter=rate_limiter
            )
            created_total += created
            duplicates_total += duplicates
            errors.extend(batch_errors)
            submit_latencies.extend(batch_latencies)
            all_job_names.update(batch_names)
            if not defer_wait:
                if queue_name:
                    from loadgen.kueue_verify import (
                        wait_for_jobs as kueue_wait_for_jobs,
                    )

                    jobs, observation, _succeeded, _failed = await kueue_wait_for_jobs(
                        apis,
                        args.namespace,
                        selector,
                        batch_names,
                        expected=created,
                        timeout_s=args.job_timeout_s,
                    )
                    kueue_scale = observation.as_dict()
                else:
                    jobs = await _wait_jobs(
                        batch, args.namespace, selector, created, args.job_timeout_s
                    )
                pods = await _list_all(core.list_namespaced_pod, args.namespace, selector)
                collected_jobs.extend(jobs)
                collected_pods.extend(pods)
            if start + count < jobs_requested:
                # Production 10k keeps the queued backlog intact: deleting a
                # wave would destroy the Kueue pending set being measured.
                cleanup_between = args.wave_cleanup == "always" or (
                    args.wave_cleanup == "auto" and not queue_name
                )
                if cleanup_between and not defer_wait:
                    # Free maxPods between waves; a single kind node cannot
                    # create hundreds of containers at once without CRI timeouts.
                    await _delete_and_wait(batch, core, args.namespace, selector)
                if args.wave_pause_s > 0:
                    await asyncio.sleep(args.wave_pause_s)
        if defer_wait:
            # Every wave is suspended/pending at this point; one final wait
            # observes the peak backlog and admission latency of all 10k Jobs.
            if queue_name:
                from loadgen.kueue_verify import wait_for_jobs as kueue_wait_for_jobs

                jobs, observation, _succeeded, _failed = await kueue_wait_for_jobs(
                    apis,
                    args.namespace,
                    selector,
                    all_job_names,
                    expected=created_total,
                    timeout_s=args.job_timeout_s,
                )
                kueue_scale = observation.as_dict()
            else:
                jobs = await _wait_jobs(
                    batch, args.namespace, selector, created_total, args.job_timeout_s
                )
            collected_jobs.extend(jobs)
            collected_pods.extend(
                await _list_all(core.list_namespaced_pod, args.namespace, selector)
            )
        stats = _stats_from_snapshot(
            collected_jobs,
            collected_pods,
            submitted=created_total,
            duplicates=duplicates_total,
            errors=errors,
            submit_latencies=submit_latencies,
            wall_seconds=time.monotonic() - phase_start,
        )
        checks = {
            "all requested Jobs created": stats.jobs_submitted == jobs_requested,
            "no lost Jobs": stats.jobs_lost == 0,
            "no failed Jobs": stats.jobs_failed == 0,
            "no duplicate Job names": stats.duplicates == 0,
            "scheduling p95 < 10s": (
                stats.scheduling_p95_s is not None and stats.scheduling_p95_s < 10.0
            ),
            "scheduling p99 < 30s": (
                stats.scheduling_p99_s is not None and stats.scheduling_p99_s < 30.0
            ),
        }
        if args.production:
            checks["production node-count guard"] = (
                len(schedulable) >= args.min_nodes or bool(args.force)
            )

        preemption = None
        if args.preempt_low > 0 and args.preempt_high > 0:
            # Completed scale Pods still count against kubelet maxPods; remove
            # them before filling the node with preemption victims.
            await _delete_and_wait(batch, core, args.namespace, selector)
            preemption = await _run_preemption(
                args=args,
                batch=batch,
                core=core,
                run_id=run_id,
                concurrency=args.concurrency,
            )
            checks["preemption triggered"] = preemption.triggered
            checks["high-priority Jobs recovered"] = (
                preemption.high_succeeded == preemption.high_jobs
            )
            checks["low-priority recovery >= 99%"] = preemption.recovery_rate >= 0.99

        kueue_suite: dict[str, Any] | None = None
        if queue_name:
            checks["Kueue quota queued workloads (pending > 0)"] = bool(
                kueue_scale and kueue_scale["pending_peak"] > 0
            )
            checks["Kueue admitted CPU within quota"] = bool(
                kueue_scale
                and kueue_scale["admitted_cpu_peak"] <= args.kueue_quota_cpu + 0.01
            )
        if args.kueue_suite:
            from loadgen.kueue_verify import run_kueue_suite

            await _delete_and_wait(batch, core, args.namespace, selector)
            kueue_suite = await run_kueue_suite(
                apis, args, run_id, build_job_manifest
            )
            for phase_name, phase in kueue_suite.get("phases", {}).items():
                checks[f"Kueue {phase_name}"] = bool(phase.get("passed"))

        finished_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "mode": "real-k8s",
            "scenario": args.scenario,
            "seed": profile.seed,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "cluster": {
                "context": args.kube_context or "current",
                "namespace": args.namespace,
                "node_count": len(inventory),
                "schedulable_node_count": len(schedulable),
                "node_cpu_allocatable": node_cpu,
                "node_memory_allocatable_mi": node_memory_mi,
                "nodes": [node.as_dict() for node in inventory],
            },
            "node_pod_distribution": pod_distribution(collected_pods),
            "production": production_metadata(
                guard=node_guard,
                plan=wave_plan,
                namespace=args.namespace,
                kueue_queue=queue_name or "",
                request_cpu=args.request_cpu,
                request_memory=args.request_memory,
                image=args.image,
            )
            if args.production
            else None,
            "scale_phase": stats.as_dict(),
            "kueue_scale_phase": kueue_scale,
            "kueue_suite": kueue_suite,
            "preemption_phase": preemption.as_dict() if preemption else None,
            "checks": checks,
            "passed": all(checks.values()),
        }
        target = Path(args.report_dir)
        target.mkdir(parents=True, exist_ok=True)
        base = f"loadgen-k8s-real-{run_id}"
        (target / f"{base}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        markdown = _render_markdown(
            profile=profile,
            args=args,
            stats=stats,
            preemption=preemption,
            node_cpu=node_cpu,
            node_memory_mi=node_memory_mi,
            checks=checks,
            started_at=started_at,
            finished_at=finished_at,
            inventory=inventory,
            distribution=pod_distribution(collected_pods),
            kueue_scale=kueue_scale,
            kueue_suite=kueue_suite,
        )
        (target / f"{base}.md").write_text(markdown, encoding="utf-8")
        print(markdown)
        print(f"[loadgen] report: {target / f'{base}.json'} / {target / f'{base}.md'}")
        return 0 if payload["passed"] else 1
    finally:
        try:
            del_selector = f"{RUN_LABEL}={run_id}"
            await batch.delete_collection_namespaced_job(
                args.namespace, label_selector=del_selector, propagation_policy="Background"
            )
        except Exception:
            logger.warning("loadgen job cleanup failed", exc_info=True)
        await api_client.close()