"""T08-07: informer watch loop, reconnect and event delegation."""

from __future__ import annotations

from services.runner.informer import JobInformer
from tests.unit.runner.conftest import job_active
from tidal.errors import UpstreamError


class RecordingReconciler:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def on_job_event(self, event_type, job):
        self.calls.append((event_type, job))


async def test_handle_event_delegates(fake_k8s) -> None:
    reconciler = RecordingReconciler()
    informer = JobInformer(fake_k8s, reconciler)
    await informer.handle_event({"type": "MODIFIED", "object": job_active()})
    assert reconciler.calls[0][0] == "MODIFIED"


async def test_run_reconnects_after_watch_error(fake_k8s) -> None:
    reconciler = RecordingReconciler()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    job = job_active()
    job["metadata"]["resourceVersion"] = "42"
    fake_k8s.stream_script = [
        {"type": "MODIFIED", "object": job},
        UpstreamError("watch reset"),
        {"type": "MODIFIED", "object": job},
    ]
    informer = JobInformer(
        fake_k8s, reconciler, sleep=fake_sleep, backoff_base_s=0.5
    )
    await informer.run(max_events=2)
    assert len(reconciler.calls) == 2
    assert len(fake_k8s.watch_calls) == 2
    assert fake_k8s.watch_calls[1] == "42", "resourceVersion resumes the watch"
    assert sleeps == [0.5]


async def test_stop_ends_loop(fake_k8s) -> None:
    reconciler = RecordingReconciler()
    informer = JobInformer(fake_k8s, reconciler)
    informer.request_stop()
    await informer.run()
    assert reconciler.calls == []


class FlakyReconciler:
    def __init__(self, failures: int) -> None:
        self.remaining = failures
        self.calls = 0

    async def on_job_event(self, event_type, job):
        self.calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            raise RuntimeError("transient reconcile failure")


async def test_handler_failure_is_retried_not_swallowed(fake_k8s) -> None:
    reconciler = FlakyReconciler(failures=1)
    fake_k8s.stream_script = [{"type": "MODIFIED", "object": job_active()}]
    informer = JobInformer(fake_k8s, reconciler, backoff_base_s=0.0)
    await informer.run(max_events=1)
    assert reconciler.calls == 1
    assert len(informer.pending) == 1
    assert informer.dead_letters == []

    await informer.retry_pending()
    assert reconciler.calls == 2
    assert informer.pending == ()
    assert informer.dead_letters == []


async def test_handler_failure_budget_exhausted_dead_letters_and_alerts(
    fake_k8s,
) -> None:
    reconciler = FlakyReconciler(failures=10)
    fake_k8s.stream_script = [{"type": "MODIFIED", "object": job_active()}]
    alerts: list[int] = []

    informer = JobInformer(
        fake_k8s,
        reconciler,
        backoff_base_s=0.0,
        max_handler_attempts=2,
        on_handler_error=lambda _event, _exc, attempts: alerts.append(attempts),
    )
    await informer.run(max_events=1)
    await informer.retry_pending()
    assert reconciler.calls == 2
    assert len(informer.dead_letters) == 1
    assert alerts == [1, 2]
    assert informer.pending == ()