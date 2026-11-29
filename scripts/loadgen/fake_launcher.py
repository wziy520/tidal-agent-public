"""Fake JobLauncher implementing the 01a §6 protocol (T-LOAD-02).

Deterministic virtual clock; drain/preemption returns exit code 75 at the next
step boundary and resumes from a non-decreasing checkpoint step.  No K8s or
wall-clock dependency.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from loadgen.model import LoadTask

EXIT_SUCCESS = 0
EXIT_FATAL = 1
EXIT_RETRYABLE = 2
EXIT_PREEMPTED = 75
PREEMPTED_STATE = "CHECKPOINTED"
STEP_INTERVAL_S = 30.0


class VirtualClock:
    """Monotonic simulated clock in seconds."""

    def __init__(self, now_s: float = 0.0) -> None:
        if now_s < 0:
            raise ValueError("clock cannot start negative")
        self._now = float(now_s)

    def now(self) -> float:
        return self._now

    def advance(self, delta_s: float) -> float:
        if delta_s < 0:
            raise ValueError("cannot move the clock backwards")
        self._now += float(delta_s)
        return self._now

    def set(self, now_s: float) -> float:
        if now_s < self._now:
            raise ValueError("cannot move the clock backwards")
        self._now = float(now_s)
        return self._now


@dataclass(frozen=True)
class FakeJob:
    name: str
    task_id: str
    attempt: int
    started_s: float
    duration_s: float
    step_interval_s: float
    planned_steps: int
    initial_checkpoint: int
    checkpoint_step: int
    drain_requested: bool
    outcome: int


@dataclass(frozen=True)
class FakeRun:
    task_id: str
    job_name: str
    exit_code: int
    checkpoint_step: int
    started_s: float
    finished_s: float
    attempt: int

    @property
    def preempted(self) -> bool:
        return self.exit_code == EXIT_PREEMPTED


OutcomeFn = Callable[[str, int], int]


class FakeJobLauncher:
    """``launch``/``cancel``/``signal_drain`` with virtual-time completion."""

    def __init__(
        self,
        clock: VirtualClock,
        *,
        outcome_fn: OutcomeFn | None = None,
        step_interval_s: float = STEP_INTERVAL_S,
    ) -> None:
        if step_interval_s <= 0:
            raise ValueError("step_interval_s must be > 0")
        self._clock = clock
        self._outcome_fn = outcome_fn or (lambda task_id, attempt: EXIT_SUCCESS)
        self._step_interval_s = step_interval_s
        self._active: dict[str, FakeJob] = {}
        self._runs: list[FakeRun] = []
        self._checkpoints: dict[str, int] = {}
        self._launches: dict[str, int] = {}

    async def launch(self, task: LoadTask, tenant: object | None = None) -> str:
        name = f"tidal-{task.id[:8]}"
        active = self._active.get(name)
        if active is not None:
            return name
        attempt = self._launches.get(task.id, 0) + 1
        self._launches[task.id] = attempt
        initial = self._checkpoints.get(task.id, 0)
        planned_steps = max(1, math.ceil(task.duration_s / self._step_interval_s))
        step_interval = task.duration_s / planned_steps
        self._active[name] = FakeJob(
            name=name,
            task_id=task.id,
            attempt=attempt,
            started_s=self._clock.now(),
            duration_s=task.duration_s,
            step_interval_s=max(1e-6, step_interval),
            planned_steps=planned_steps,
            initial_checkpoint=initial,
            checkpoint_step=initial,
            drain_requested=False,
            outcome=int(self._outcome_fn(task.id, attempt)),
        )
        return name

    async def cancel(self, job_name: str) -> None:
        self._active.pop(job_name, None)

    async def signal_drain(self, job_name: str) -> None:
        job = self._active.get(job_name)
        if job is None:
            return
        self._active[job_name] = replace(job, drain_requested=True)

    async def preempt(self, job_name: str) -> None:
        await self.signal_drain(job_name)

    def tick(self, now_s: float | None = None) -> tuple[FakeRun, ...]:
        now = self._clock.now() if now_s is None else now_s
        finished: list[FakeRun] = []
        for name, job in list(self._active.items()):
            elapsed = now - job.started_s
            if job.drain_requested and elapsed >= job.step_interval_s:
                finished.append(self._finish(name, job, now, EXIT_PREEMPTED))
            elif elapsed >= job.duration_s:
                finished.append(self._finish(name, job, now, job.outcome))
        return tuple(finished)

    def _finish(self, name: str, job: FakeJob, now: float, exit_code: int) -> FakeRun:
        elapsed = max(0.0, now - job.started_s)
        steps = int(elapsed // job.step_interval_s)
        checkpoint = min(
            job.planned_steps,
            max(job.initial_checkpoint, job.initial_checkpoint + steps),
        )
        if exit_code == EXIT_PREEMPTED and checkpoint <= job.initial_checkpoint:
            checkpoint = min(job.planned_steps, job.initial_checkpoint + 1)
        self._checkpoints[job.task_id] = max(
            self._checkpoints.get(job.task_id, 0), checkpoint
        )
        self._active.pop(name, None)
        run = FakeRun(
            task_id=job.task_id,
            job_name=name,
            exit_code=exit_code,
            checkpoint_step=checkpoint,
            started_s=job.started_s,
            finished_s=now,
            attempt=job.attempt,
        )
        self._runs.append(run)
        return run

    def job(self, job_name: str) -> FakeJob | None:
        return self._active.get(job_name)

    def active_count(self) -> int:
        return len(self._active)

    def active_jobs(self) -> tuple[FakeJob, ...]:
        return tuple(self._active.values())

    def checkpoint(self, task_id: str) -> int:
        return self._checkpoints.get(task_id, 0)

    def runs(self) -> tuple[FakeRun, ...]:
        return tuple(self._runs)