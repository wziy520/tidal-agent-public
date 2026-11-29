"""Kueue admission, quota, borrowing, preemption and HoldAndDrain verification.

This module is driven by ``loadgen --mode real --transport k8s --kueue-suite``.
It creates real ``batch/v1`` Jobs that are suspended and carry the Kueue
``kueue.x-k8s.io/queue-name`` label, then observes the Kueue ``Workload``
objects to measure admission latency, quota enforcement, cohort borrowing,
preemption recovery and the ``stopPolicy: HoldAndDrain`` tide-window switch.

Everything here talks to the real API server; there is no simulation.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from loadgen.k8s_manifests import HIGH_PRIORITY, LOW_PRIORITY, PHASE_LABEL, RUN_LABEL
from loadgen.k8s_units import parse_cpu_quantity
from loadgen.kueue_models import (
    KUEUE_GROUP,
    KUEUE_VERSION,
    BorrowPhase,
    HoldDrainPhase,
    KubeAPIs,
    KueueObservation,
    KueuePreemptionPhase,
    ManifestFactory,
    QuotaPhase,
    summarize_workloads,
)
from loadgen.report import percentile


def _job_terminal(job: Any) -> bool:
    if (job.status.succeeded or 0) >= 1:
        return True
    for condition in job.status.conditions or []:
        if condition.type == "Failed" and condition.status == "True":
            return True
    return False


def _job_succeeded(job: Any) -> bool:
    return (job.status.succeeded or 0) >= 1


def _job_failed(job: Any) -> bool:
    for condition in job.status.conditions or []:
        if condition.type == "Failed" and condition.status == "True":
            return True
    return False


async def _list_all(list_fn: Any, namespace: str, selector: str) -> list[Any]:
    from kubernetes_asyncio.client.exceptions import ApiException

    items: list[Any] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"label_selector": selector, "limit": 500}
        if token:
            kwargs["_continue"] = token
        response = None
        for attempt in range(6):
            try:
                response = await list_fn(namespace, **kwargs)
                break
            except ApiException as exc:
                if exc.status in {429, 500, 502, 503, 504} and attempt < 5:
                    await asyncio.sleep(0.5 * 2**attempt)
                    continue
                raise
        if response is None:  # pragma: no cover - defensive
            raise RuntimeError("list response missing")
        items.extend(response.items)
        token = getattr(response.metadata, "_continue", None)
        if not token:
            return items


async def _list_workloads(apis: KubeAPIs, namespace: str) -> list[dict[str, Any]]:
    from kubernetes_asyncio.client.exceptions import ApiException

    for attempt in range(6):
        try:
            response = await apis.custom.list_namespaced_custom_object(
                KUEUE_GROUP, KUEUE_VERSION, namespace, "workloads"
            )
            return list(response.get("items") or [])
        except ApiException as exc:
            if exc.status in {429, 500, 502, 503, 504} and attempt < 5:
                await asyncio.sleep(0.5 * 2**attempt)
                continue
            raise
    return []  # pragma: no cover - unreachable


async def _submit_jobs(
    apis: KubeAPIs,
    manifests: list[dict[str, Any]],
    concurrency: int,
) -> tuple[int, int, list[str]]:
    from kubernetes_asyncio.client.exceptions import ApiException

    semaphore = asyncio.Semaphore(concurrency)
    created = 0
    duplicates = 0
    errors: list[str] = []

    async def submit(manifest: dict[str, Any]) -> None:
        nonlocal created, duplicates
        async with semaphore:
            for attempt in range(4):
                try:
                    await apis.batch.create_namespaced_job(
                        manifest["metadata"]["namespace"], manifest
                    )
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
    return created, duplicates, errors


async def _delete_phase(
    apis: KubeAPIs,
    namespace: str,
    selector: str,
    timeout_s: float = 120.0,
) -> None:
    from kubernetes_asyncio.client.exceptions import ApiException

    for attempt in range(6):
        try:
            await apis.batch.delete_collection_namespaced_job(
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
        jobs = await _list_all(apis.batch.list_namespaced_job, namespace, selector)
        if not jobs:
            return
        await asyncio.sleep(1.0)


async def wait_for_jobs(
    apis: KubeAPIs,
    namespace: str,
    selector: str,
    job_names: set[str],
    expected: int,
    timeout_s: float,
    poll_s: float = 1.0,
) -> tuple[list[Any], KueueObservation, int, int]:
    """Wait for Jobs to finish, tracking Kueue admission peaks.

    Returns ``(jobs, observation, succeeded, failed)``.
    """

    deadline = time.monotonic() + timeout_s
    admitted_peak = 0
    pending_peak = 0
    cpu_peak = 0.0
    evictions_peak = 0
    jobs: list[Any] = []
    while True:
        jobs = await _list_all(apis.batch.list_namespaced_job, namespace, selector)
        workloads = await _list_workloads(apis, namespace)
        admitted, pending, cpu, evicted, _finished, _latencies = summarize_workloads(
            workloads, job_names
        )
        admitted_peak = max(admitted_peak, admitted)
        pending_peak = max(pending_peak, pending)
        cpu_peak = max(cpu_peak, cpu)
        evictions_peak = max(evictions_peak, evicted)
        terminal = sum(1 for job in jobs if _job_terminal(job))
        if terminal >= expected or time.monotonic() > deadline:
            break
        await asyncio.sleep(poll_s)

    workloads = await _list_workloads(apis, namespace)
    _admitted, _pending, _cpu, evicted, _finished, latencies = summarize_workloads(
        workloads, job_names
    )
    evictions_peak = max(evictions_peak, evicted)
    succeeded = sum(1 for job in jobs if _job_succeeded(job))
    failed = sum(1 for job in jobs if _job_failed(job))
    observation = KueueObservation(
        admitted_peak=admitted_peak,
        pending_peak=pending_peak,
        admitted_cpu_peak=cpu_peak,
        evictions=evictions_peak,
        admission_p50_s=percentile(latencies, 50) if latencies else None,
        admission_p95_s=percentile(latencies, 95) if latencies else None,
        admission_p99_s=percentile(latencies, 99) if latencies else None,
        workloads=len(job_names),
    )
    return jobs, observation, succeeded, failed


def _job_manifests(
    *,
    make_manifest: ManifestFactory,
    prefix: str,
    count: int,
    namespace: str,
    run_id: str,
    phase: str,
    image: str,
    duration_s: float,
    cpu: str,
    memory: str,
    priority_class: str,
    queue_name: str,
    backoff_limit: int,
) -> list[dict[str, Any]]:
    return [
        make_manifest(
            name=f"lg-{run_id}-{prefix}-{index:04d}",
            namespace=namespace,
            run_id=run_id,
            phase=phase,
            index=index,
            image=image,
            duration_s=duration_s,
            priority_class=priority_class,
            request_cpu=cpu,
            request_memory=memory,
            backoff_limit=backoff_limit,
            queue_name=queue_name,
        )
        for index in range(count)
    ]


async def _run_quota_phase(
    apis: KubeAPIs,
    args: Any,
    run_id: str,
    make_manifest: ManifestFactory,
) -> QuotaPhase:
    phase = "kueue-quota"
    namespace = args.kueue_namespace
    selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}={phase}"
    count = args.kueue_quota_jobs
    cpu_cores = parse_cpu_quantity(args.kueue_job_cpu)
    manifests = _job_manifests(
        make_manifest=make_manifest,
        prefix="kq",
        count=count,
        namespace=namespace,
        run_id=run_id,
        phase=phase,
        image=args.image,
        duration_s=args.kueue_job_duration_s,
        cpu=args.kueue_job_cpu,
        memory="32Mi",
        priority_class=LOW_PRIORITY,
        queue_name=args.kueue_queue,
        backoff_limit=3,
    )
    job_names = {manifest["metadata"]["name"] for manifest in manifests}
    started = time.monotonic()
    created, _duplicates, errors = await _submit_jobs(apis, manifests, args.concurrency)
    _jobs, observation, succeeded, failed = await wait_for_jobs(
        apis,
        namespace,
        selector,
        job_names,
        expected=created,
        timeout_s=args.kueue_timeout_s,
    )
    wall = time.monotonic() - started
    lost = max(0, created - succeeded - failed)
    reasons: list[str] = []
    if not errors:
        reasons.append("no submit errors")
    else:
        reasons.append(f"submit errors: {errors[:3]}")
    if observation.pending_peak > 0:
        reasons.append("quota queued workloads (pending > 0)")
    else:
        reasons.append("no pending workloads observed")
    quota = args.kueue_quota_cpu
    within_quota = observation.admitted_cpu_peak <= quota + 0.01
    if within_quota:
        reasons.append(f"admitted CPU {observation.admitted_cpu_peak:.2f} <= quota {quota:.2f}")
    else:
        reasons.append(f"admitted CPU {observation.admitted_cpu_peak:.2f} > quota {quota:.2f}")
    if succeeded == count:
        reasons.append("all quota-phase Jobs eventually succeeded")
    else:
        reasons.append(f"quota-phase Jobs succeeded {succeeded}/{count}")
    passed = (
        not errors
        and observation.pending_peak > 0
        and within_quota
        and succeeded == count
        and lost == 0
    )
    await _delete_phase(apis, namespace, selector)
    return QuotaPhase(
        jobs=count,
        cpu_request_cores=round(cpu_cores, 4),
        nominal_quota_cores=quota,
        observation=observation,
        succeeded=succeeded,
        failed=failed,
        lost=lost,
        wall_seconds=wall,
        passed=passed,
        reasons=tuple(reasons),
    )


async def _run_borrow_phase(
    apis: KubeAPIs,
    args: Any,
    run_id: str,
    make_manifest: ManifestFactory,
) -> BorrowPhase:
    phase = "kueue-borrow"
    namespace = args.kueue_borrow_namespace
    selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}={phase}"
    count = args.kueue_borrow_jobs
    manifests = _job_manifests(
        make_manifest=make_manifest,
        prefix="kb",
        count=count,
        namespace=namespace,
        run_id=run_id,
        phase=phase,
        image=args.image,
        duration_s=args.kueue_job_duration_s,
        cpu=args.kueue_job_cpu,
        memory="32Mi",
        priority_class=LOW_PRIORITY,
        queue_name=args.kueue_borrow_queue,
        backoff_limit=3,
    )
    job_names = {manifest["metadata"]["name"] for manifest in manifests}
    started = time.monotonic()
    created, _duplicates, _errors = await _submit_jobs(apis, manifests, args.concurrency)
    _jobs, observation, succeeded, failed = await wait_for_jobs(
        apis,
        namespace,
        selector,
        job_names,
        expected=created,
        timeout_s=args.kueue_timeout_s,
    )
    wall = time.monotonic() - started
    borrowed = max(0.0, observation.admitted_cpu_peak - args.kueue_borrow_nominal_cpu)
    passed = (
        succeeded == count
        and borrowed > 0.0
        and observation.admitted_cpu_peak
        <= args.kueue_borrow_nominal_cpu + args.kueue_borrow_limit_cpu + 0.01
    )
    await _delete_phase(apis, namespace, selector)
    return BorrowPhase(
        jobs=count,
        nominal_quota_cores=args.kueue_borrow_nominal_cpu,
        borrowing_limit_cores=args.kueue_borrow_limit_cpu,
        observation=observation,
        succeeded=succeeded,
        failed=failed,
        borrowed_cpu_peak=borrowed,
        wall_seconds=wall,
        passed=passed,
    )


async def _run_preemption_phase(
    apis: KubeAPIs,
    args: Any,
    run_id: str,
    make_manifest: ManifestFactory,
) -> KueuePreemptionPhase:
    namespace = args.kueue_namespace
    low_phase = "kueue-preempt-low"
    high_phase = "kueue-preempt-high"
    low_selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}={low_phase}"
    high_selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}={high_phase}"
    low_count = args.kueue_preempt_low
    high_count = args.kueue_preempt_high
    low_manifests = _job_manifests(
        make_manifest=make_manifest,
        prefix="kl",
        count=low_count,
        namespace=namespace,
        run_id=run_id,
        phase=low_phase,
        image=args.image,
        duration_s=args.kueue_preempt_duration_s,
        cpu=args.kueue_job_cpu,
        memory="32Mi",
        priority_class=LOW_PRIORITY,
        queue_name=args.kueue_queue,
        backoff_limit=10,
    )
    high_manifests = _job_manifests(
        make_manifest=make_manifest,
        prefix="kh",
        count=high_count,
        namespace=namespace,
        run_id=run_id,
        phase=high_phase,
        image=args.image,
        duration_s=args.kueue_job_duration_s,
        cpu=args.kueue_job_cpu,
        memory="32Mi",
        priority_class=HIGH_PRIORITY,
        queue_name=args.kueue_queue,
        backoff_limit=0,
    )
    low_names = {manifest["metadata"]["name"] for manifest in low_manifests}

    await _submit_jobs(apis, low_manifests, args.concurrency)
    deadline = time.monotonic() + 120
    running_before = 0
    while time.monotonic() < deadline:
        jobs = await _list_all(apis.batch.list_namespaced_job, namespace, low_selector)
        running_before = sum(1 for job in jobs if (job.status.active or 0) > 0)
        if running_before >= max(1, int(low_count * 0.8)):
            break
        await asyncio.sleep(1.0)

    high_submit_wall = datetime.now(UTC)
    await _submit_jobs(apis, high_manifests, args.concurrency)

    evictions_peak = 0
    deadline = (
        time.monotonic()
        + args.kueue_timeout_s
        + args.kueue_preempt_duration_s
    )
    while True:
        low_jobs = await _list_all(apis.batch.list_namespaced_job, namespace, low_selector)
        high_jobs = await _list_all(apis.batch.list_namespaced_job, namespace, high_selector)
        workloads = await _list_workloads(apis, namespace)
        _a, _p, _c, evicted, _f, _lat = summarize_workloads(workloads, low_names)
        evictions_peak = max(evictions_peak, evicted)
        high_terminal = sum(1 for job in high_jobs if _job_terminal(job))
        low_terminal = sum(1 for job in low_jobs if _job_terminal(job))
        if high_terminal >= high_count and low_terminal >= low_count:
            break
        if time.monotonic() > deadline:
            break
        await asyncio.sleep(1.0)

    low_jobs = await _list_all(apis.batch.list_namespaced_job, namespace, low_selector)
    high_jobs = await _list_all(apis.batch.list_namespaced_job, namespace, high_selector)
    workloads = await _list_workloads(apis, namespace)
    _a, _p, _c, evicted, _f, _lat = summarize_workloads(workloads, low_names)
    evictions_peak = max(evictions_peak, evicted)
    high_succeeded = sum(1 for job in high_jobs if _job_succeeded(job))
    low_succeeded = sum(1 for job in low_jobs if _job_succeeded(job))
    low_failed = sum(1 for job in low_jobs if _job_failed(job))
    high_completions = [
        job.status.completion_time
        for job in high_jobs
        if job.status.completion_time is not None
    ]
    low_completions = [
        job.status.completion_time
        for job in low_jobs
        if job.status.completion_time is not None
    ]
    high_completion = (
        max(high_completions) - high_submit_wall if high_completions else None
    )
    low_recovery = max(low_completions) - high_submit_wall if low_completions else None
    recovery_rate = low_succeeded / low_count if low_count else 1.0
    passed = (
        evictions_peak > 0
        and high_succeeded == high_count
        and recovery_rate >= 0.99
    )
    await _delete_phase(apis, namespace, low_selector)
    await _delete_phase(apis, namespace, high_selector)
    return KueuePreemptionPhase(
        low_jobs=low_count,
        high_jobs=high_count,
        low_running_before=running_before,
        evicted_workloads=evictions_peak,
        high_succeeded=high_succeeded,
        low_succeeded=low_succeeded,
        low_failed=low_failed,
        high_completion_seconds=(
            round(high_completion.total_seconds(), 3) if high_completion else None
        ),
        low_recovery_seconds=(
            round(low_recovery.total_seconds(), 3) if low_recovery else None
        ),
        recovery_rate=recovery_rate,
        passed=passed,
    )


async def _patch_stop_policy(apis: KubeAPIs, cluster_queue: str, policy: str) -> None:
    await apis.custom.patch_cluster_custom_object(
        KUEUE_GROUP,
        KUEUE_VERSION,
        "clusterqueues",
        cluster_queue,
        {"spec": {"stopPolicy": policy}},
        # The generated client otherwise defaults to JSON Patch, which rejects
        # a merge-style body.
        _content_type="application/merge-patch+json",
    )


async def _run_hold_drain_phase(
    apis: KubeAPIs,
    args: Any,
    run_id: str,
    make_manifest: ManifestFactory,
) -> HoldDrainPhase:
    phase = "kueue-holddrain"
    namespace = args.kueue_namespace
    selector = f"{RUN_LABEL}={run_id},{PHASE_LABEL}={phase}"
    count = args.kueue_hold_drain_jobs
    manifests = _job_manifests(
        make_manifest=make_manifest,
        prefix="khd",
        count=count,
        namespace=namespace,
        run_id=run_id,
        phase=phase,
        image=args.image,
        duration_s=args.kueue_hold_drain_duration_s,
        cpu=args.kueue_job_cpu,
        memory="32Mi",
        priority_class=LOW_PRIORITY,
        queue_name=args.kueue_queue,
        backoff_limit=3,
    )
    job_names = {manifest["metadata"]["name"] for manifest in manifests}
    created, _duplicates, _errors = await _submit_jobs(apis, manifests, args.concurrency)

    deadline = time.monotonic() + 180
    admitted_before = 0
    while time.monotonic() < deadline:
        workloads = await _list_workloads(apis, namespace)
        admitted, _p, _c, _e, _f, _lat = summarize_workloads(workloads, job_names)
        admitted_before = admitted
        if admitted >= created:
            break
        await asyncio.sleep(1.0)

    eviction_start = time.monotonic()
    await _patch_stop_policy(apis, args.kueue_cluster_queue, "HoldAndDrain")
    evicted_jobs = 0
    eviction_seconds: float | None = None
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        jobs = await _list_all(apis.batch.list_namespaced_job, namespace, selector)
        suspended = sum(1 for job in jobs if bool(job.spec.suspend))
        workloads = await _list_workloads(apis, namespace)
        _a, _p, _c, evicted, _f, _lat = summarize_workloads(workloads, job_names)
        evicted_jobs = max(evicted, suspended)
        if evicted_jobs >= created:
            eviction_seconds = time.monotonic() - eviction_start
            break
        await asyncio.sleep(0.5)

    await _patch_stop_policy(apis, args.kueue_cluster_queue, "None")
    readmission_start = time.monotonic()
    readmission_seconds: float | None = None
    resumed_jobs = 0
    deadline = (
        time.monotonic()
        + args.kueue_timeout_s
        + args.kueue_hold_drain_duration_s
    )
    while time.monotonic() < deadline:
        jobs = await _list_all(apis.batch.list_namespaced_job, namespace, selector)
        workloads = await _list_workloads(apis, namespace)
        admitted, _p, _c, _e, _f, _lat = summarize_workloads(workloads, job_names)
        resumed_jobs = max(resumed_jobs, admitted)
        if admitted > 0 and readmission_seconds is None:
            readmission_seconds = time.monotonic() - readmission_start
        terminal = sum(1 for job in jobs if _job_terminal(job))
        if terminal >= created:
            break
        await asyncio.sleep(1.0)

    jobs = await _list_all(apis.batch.list_namespaced_job, namespace, selector)
    succeeded = sum(1 for job in jobs if _job_succeeded(job))
    failed = sum(1 for job in jobs if _job_failed(job))
    recovery_rate = succeeded / count if count else 1.0
    passed = evicted_jobs > 0 and recovery_rate >= 0.99
    await _delete_phase(apis, namespace, selector)
    return HoldDrainPhase(
        jobs=count,
        admitted_before=admitted_before,
        evicted_jobs=evicted_jobs,
        eviction_seconds=round(eviction_seconds, 3) if eviction_seconds else None,
        resumed_jobs=resumed_jobs,
        readmission_seconds=(
            round(readmission_seconds, 3) if readmission_seconds is not None else None
        ),
        succeeded=succeeded,
        failed=failed,
        recovery_rate=recovery_rate,
        passed=passed,
    )


async def run_kueue_suite(
    apis: KubeAPIs,
    args: Any,
    run_id: str,
    make_manifest: ManifestFactory,
) -> dict[str, Any]:
    """Run every configured Kueue phase and return a JSON-ready summary."""

    summary: dict[str, Any] = {
        "cluster_queue": args.kueue_cluster_queue,
        "local_queue": args.kueue_queue,
        "phases": {},
    }
    phases: dict[str, Any] = summary["phases"]
    if args.kueue_quota_jobs > 0:
        phases["quota_admission"] = (
            await _run_quota_phase(apis, args, run_id, make_manifest)
        ).as_dict()
    if args.kueue_borrow_jobs > 0:
        phases["cohort_borrowing"] = (
            await _run_borrow_phase(apis, args, run_id, make_manifest)
        ).as_dict()
    if args.kueue_preempt_low > 0 and args.kueue_preempt_high > 0:
        phases["preemption"] = (
            await _run_preemption_phase(apis, args, run_id, make_manifest)
        ).as_dict()
    if args.kueue_hold_drain_jobs > 0:
        phases["hold_and_drain"] = (
            await _run_hold_drain_phase(apis, args, run_id, make_manifest)
        ).as_dict()
    return summary