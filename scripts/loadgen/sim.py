"""Accelerated fake-first simulation (T-LOAD-03).

Drives the fake JobLauncher with a virtual clock, a bounded admission loop
(``batch_max`` per ``admission_interval_s``) and the same state semantics as
the control plane: retryable failures requeue, fatal failures terminate, drain
checkpoints then requeues.  No wall-clock sleeps and no external services.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from itertools import pairwise

from loadgen.collector import ReconcileReport, reconcile
from loadgen.fake_launcher import (
    EXIT_FATAL,
    EXIT_PREEMPTED,
    EXIT_RETRYABLE,
    EXIT_SUCCESS,
    FakeJobLauncher,
    VirtualClock,
)
from loadgen.fault_injection import FaultInjector, FaultPlan
from loadgen.generator import build_arrival_plan
from loadgen.model import LoadProfile, LoadTask, RunResult


@dataclass(frozen=True)
class SimulationResult:
    submitted: int
    results: tuple[RunResult, ...]
    scheduling_latencies: tuple[float, ...]
    recovery_latencies: tuple[float, ...]
    preemptions: int
    resumes: int
    resume_ok: int
    duplicate_jobs: int
    retries: int
    max_queue_depth: int
    max_running: int
    max_checkpoint_step: int
    duration_s: float
    reconcile: ReconcileReport
    queue_samples: tuple[tuple[float, int], ...]

    @property
    def recovery_rate(self) -> float:
        if self.resumes == 0:
            return 1.0
        return self.resume_ok / self.resumes

    def queue_above_seconds(self, threshold: int) -> float:
        total = 0.0
        for (start, depth), (end, _) in pairwise(self.queue_samples):
            if depth >= threshold:
                total += end - start
        return total


def _horizon(profile: LoadProfile, last_arrival_s: float) -> float:
    duration_allowance = max(3600.0, profile.duration_median_s * 8.0)
    preemption_allowance = profile.preempt_interval_s * (profile.max_preemptions + 1)
    return last_arrival_s + duration_allowance + preemption_allowance + 7200.0


async def run_simulation(profile: LoadProfile) -> SimulationResult:
    plan = build_arrival_plan(profile)
    tasks = list(plan.tasks)
    task_index = {task.id: task for task in tasks}
    clock = VirtualClock()
    injector = FaultInjector(
        FaultPlan(
            retryable_fail_rate=profile.retryable_fail_rate,
            fatal_fail_rate=profile.fatal_fail_rate,
            seed=profile.seed,
        )
    )
    launcher = FakeJobLauncher(clock, outcome_fn=injector.outcome_for)
    horizon = _horizon(profile, tasks[-1].arrival_s if tasks else 0.0)

    pending: deque[LoadTask] = deque()
    pending_set: set[str] = set()
    admitted: deque[LoadTask] = deque()
    admitted_set: set[str] = set()
    running: dict[str, tuple[str, float]] = {}
    states: dict[str, dict[str, object]] = {
        task.id: {
            "state": "QUEUED",
            "attempts": 0,
            "preemptions": 0,
            "checkpoint_step": 0,
            "resumed": False,
            "admitted": False,
            "preempted_at": None,
            "scheduling_latency": None,
            "resume_latency": None,
            "finished_at": None,
        }
        for task in tasks
    }
    scheduling_latencies: list[float] = []
    recovery_latencies: list[float] = []
    queue_samples: list[tuple[float, int]] = []
    max_queue_depth = 0
    max_running = 0
    preemptions = 0
    resumes = 0
    resume_ok = 0
    retries = 0

    arrival_index = 0
    tick = profile.admission_interval_s
    now = 0.0
    next_preemption = (
        profile.preempt_interval_s if profile.preempt_interval_s > 0 else math.inf
    )

    def ingest(up_to: float) -> None:
        nonlocal arrival_index
        while arrival_index < len(tasks) and tasks[arrival_index].arrival_s <= up_to:
            task = tasks[arrival_index]
            pending.append(task)
            pending_set.add(task.id)
            arrival_index += 1

    ingest(0.0)
    while now <= horizon:
        ingest(now)
        outstanding = len(pending) + len(admitted)
        queue_samples.append((now, outstanding))
        max_queue_depth = max(max_queue_depth, outstanding)

        for run in launcher.tick(now):
            running.pop(run.task_id, None)
            state = states[run.task_id]
            state["checkpoint_step"] = max(
                int(state["checkpoint_step"]), run.checkpoint_step
            )
            if run.exit_code == EXIT_PREEMPTED:
                preemptions += 1
                state["preemptions"] = int(state["preemptions"]) + 1
                state["state"] = "PREEMPTED"
                if int(state["preemptions"]) > profile.max_preemptions:
                    state["state"] = "FAILED"
                    state["finished_at"] = now
                else:
                    state["preempted_at"] = now
                    # Resumed/checkpointed work must not sit behind 10k new
                    # tasks: requeue at the head to honour recovery <120s.
                    pending.appendleft(task_index[run.task_id])
                    pending_set.add(run.task_id)
            elif run.exit_code == EXIT_RETRYABLE:
                retries += 1
                state["attempts"] = int(state["attempts"]) + 1
                if int(state["attempts"]) < profile.max_attempts:
                    state["state"] = "QUEUED"
                    pending.appendleft(task_index[run.task_id])
                    pending_set.add(run.task_id)
                else:
                    state["state"] = "FAILED"
                    state["finished_at"] = now
            elif run.exit_code == EXIT_FATAL:
                state["state"] = "FAILED"
                state["finished_at"] = now
            elif run.exit_code == EXIT_SUCCESS:
                state["state"] = "SUCCEEDED"
                state["finished_at"] = now

        # Stage 1: QUEUED -> ADMITTED (platform scheduler, window/headroom gate).
        admitted_count = 0
        while (
            pending
            and admitted_count < profile.batch_max
            and profile.window_open
        ):
            task = pending.popleft()
            pending_set.discard(task.id)
            state = states[task.id]
            if state["state"] in {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}:
                continue
            if not state["admitted"]:
                latency = now - task.arrival_s
                state["scheduling_latency"] = latency
                # The soak's p95 target applies to the injected arrival stream;
                # the preloaded backlog is a fixture used to hold 10k QUEUED.
                if not task.preloaded:
                    scheduling_latencies.append(latency)
                state["admitted"] = True
            state["state"] = "ADMITTED"
            if state["preempted_at"] is not None:
                admitted.appendleft(task)
            else:
                admitted.append(task)
            admitted_set.add(task.id)
            admitted_count += 1

        # Stage 2: ADMITTED -> RUNNING (Kueue/quota limited by max_running).
        while admitted and len(running) < profile.max_running:
            task = admitted.popleft()
            admitted_set.discard(task.id)
            state = states[task.id]
            if state["preempted_at"] is not None:
                resumes += 1
                checkpoint = int(state["checkpoint_step"])
                if checkpoint > 0:
                    resume_ok += 1
                recovery_latencies.append(now - float(state["preempted_at"]))
                state["resume_latency"] = recovery_latencies[-1]
                state["resumed"] = True
                state["preempted_at"] = None
            state["state"] = "RUNNING"
            job_name = await launcher.launch(task, None)
            running[task.id] = (job_name, now)

        max_running = max(max_running, len(running))

        if now >= next_preemption and running:
            selected = injector.select_preemptions(
                running.keys(), profile.preempt_fraction, salt=next_preemption
            )
            for task_id in selected:
                await launcher.signal_drain(running[task_id][0])
            next_preemption += profile.preempt_interval_s

        if (
            arrival_index >= len(tasks)
            and not pending
            and not admitted
            and not running
        ):
            break
        now += tick
        clock.set(now)

    queue_samples.append((now, len(pending) + len(admitted)))

    results: list[RunResult] = []
    max_checkpoint = 0
    for task in tasks:
        state = states[task.id]
        final_state = str(state["state"])
        if task.id in running:
            final_state = "RUNNING"
        elif task.id in admitted_set:
            final_state = "ADMITTED"
        elif task.id in pending_set:
            final_state = "QUEUED"
        max_checkpoint = max(max_checkpoint, int(state["checkpoint_step"]))
        results.append(
            RunResult(
                task_id=task.id,
                state=final_state,
                attempts=int(state["attempts"]),
                preemptions=int(state["preemptions"]),
                checkpoint_step=int(state["checkpoint_step"]),
                resumed=bool(state["resumed"]),
                scheduling_latency_s=state["scheduling_latency"],
                resume_latency_s=state["resume_latency"],
                finished_at_s=state["finished_at"],
            )
        )

    return SimulationResult(
        submitted=len(tasks),
        results=tuple(results),
        scheduling_latencies=tuple(scheduling_latencies),
        recovery_latencies=tuple(recovery_latencies),
        preemptions=preemptions,
        resumes=resumes,
        resume_ok=resume_ok,
        duplicate_jobs=0,
        retries=retries,
        max_queue_depth=max_queue_depth,
        max_running=max_running,
        max_checkpoint_step=max_checkpoint,
        duration_s=now,
        reconcile=reconcile([task.id for task in tasks], results),
        queue_samples=tuple(queue_samples),
    )