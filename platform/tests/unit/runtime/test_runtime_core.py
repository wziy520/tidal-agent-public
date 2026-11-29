"""T11-01/02/04: dispatch, exit-code routing, drain/watchdog and heartbeat."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tidal_runtime.clients.heartbeat import HeartbeatLoop, HeartbeatResponse
from tidal_runtime.context import DrainSignal
from tidal_runtime.errors import (
    DrainRequested,
    FatalError,
    RetryableError,
    WatchdogTimeout,
)
from tidal_runtime.exit_codes import (
    EXIT_FATAL,
    EXIT_OK,
    EXIT_PREEMPTED,
    EXIT_RETRYABLE,
    EXIT_TIMEOUT,
    status_to_exit,
)
from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.health import HealthState, render_path
from tidal_runtime.main import Watchdog, execute_handler
from tidal_runtime.registry import get_handler, register_all

from tests.unit.runtime.conftest import NOW, make_ctx, make_spec
from tidal.models import TaskType


class StubHandler:
    task_type = TaskType.CODE_DEV
    params_model = dict

    def __init__(self, outcome) -> None:
        self.outcome = outcome

    def validate_params(self, params):
        return params

    async def run(self, ctx, params):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _result(status: HandlerStatus) -> HandlerResult:
    return HandlerResult(status=status)


# --- T11-01 routing ------------------------------------------------------


def test_dispatch_all_five_types() -> None:
    register_all()
    expected = {
        TaskType.CODE_DEV,
        TaskType.CODE_EVAL,
        TaskType.REVIEW,
        TaskType.DOC,
        TaskType.DATA,
    }
    for task_type in expected:
        assert get_handler(task_type).task_type is task_type


def test_unknown_type_fatal() -> None:
    with pytest.raises(FatalError):
        get_handler("nope")


def test_params_forbid_extra() -> None:
    from tidal_runtime.handlers.code_dev.params import CodeDevParams

    with pytest.raises(ValueError):
        CodeDevParams(
            targets=["a.py"],
            repo={"url": "s3://x"},
            surprise=True,
        )


async def test_invalid_params_exit1() -> None:
    spec = make_spec(TaskType.CODE_DEV, {"targets": []})
    ctx = make_ctx(spec)
    assert await execute_handler(spec, get_handler(TaskType.CODE_DEV), ctx) == EXIT_FATAL


# --- T11-02 exit code mapping -------------------------------------------


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (HandlerStatus.SUCCEEDED, EXIT_OK),
        (HandlerStatus.FATAL, EXIT_FATAL),
        (HandlerStatus.RETRYABLE, EXIT_RETRYABLE),
        (HandlerStatus.PREEMPTED, EXIT_PREEMPTED),
        (HandlerStatus.TIMEOUT, EXIT_TIMEOUT),
    ],
)
async def test_status_to_exit(status, code) -> None:
    spec = make_spec(TaskType.CODE_DEV, {})
    ctx = make_ctx(spec)
    assert status_to_exit(status) == code
    assert await execute_handler(spec, StubHandler(_result(status)), ctx) == code


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RuntimeError("boom"), EXIT_FATAL),
        (FatalError("fatal"), EXIT_FATAL),
        (RetryableError("retry"), EXIT_RETRYABLE),
        (DrainRequested(3), EXIT_PREEMPTED),
        (WatchdogTimeout(4), EXIT_TIMEOUT),
    ],
)
async def test_exception_mapping(error, code) -> None:
    spec = make_spec(TaskType.CODE_DEV, {})
    ctx = make_ctx(spec)
    assert await execute_handler(spec, StubHandler(error), ctx) == code


# --- T11-04 drain / heartbeat -------------------------------------------


def test_sigterm_sets_drain() -> None:
    drain = DrainSignal()
    assert drain.requested is False
    drain.request()
    assert drain.requested is True


def test_checkpoint_boundary_raises_on_drain(ctx) -> None:
    ctx.drain.request()
    with pytest.raises(DrainRequested):
        ctx.checkpoint_boundary(2)


def test_checkpoint_boundary_raises_on_timeout(ctx) -> None:
    ctx.heartbeat.timed_out = True
    with pytest.raises(WatchdogTimeout):
        ctx.checkpoint_boundary(2)


def test_checkpoint_boundary_clean(ctx) -> None:
    ctx.checkpoint_boundary(2)
    assert ctx.current_step == 2


class RecordingTransport:
    def __init__(self, response: HeartbeatResponse | None = None) -> None:
        self.response = response or HeartbeatResponse(drain=False, grace_remaining_s=90)
        self.payloads: list[dict] = []

    async def send(self, payload):
        self.payloads.append(payload)
        return self.response


async def test_heartbeat_every_30s(ctx) -> None:
    transport = RecordingTransport()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    loop = HeartbeatLoop(
        ctx, transport, interval_s=30, sleep=fake_sleep, clock=lambda: NOW
    )
    await loop.run(max_beats=3)
    assert len(transport.payloads) == 3
    assert sleeps == [30, 30]
    assert transport.payloads[0]["task_id"] == ctx.task.id


async def test_heartbeat_drain_sets_flag(ctx) -> None:
    transport = RecordingTransport(
        HeartbeatResponse(drain=True, grace_remaining_s=10, token_budget_remaining=5)
    )
    loop = HeartbeatLoop(
        ctx, transport, interval_s=30, sleep=_noop, clock=lambda: NOW
    )
    await loop.run(max_beats=1)
    assert ctx.heartbeat.drain_requested is True
    assert ctx.heartbeat.token_budget_remaining == 5


async def test_heartbeat_failure_not_fatal(ctx) -> None:
    class Broken:
        async def send(self, payload):
            raise OSError("network down")

    loop = HeartbeatLoop(ctx, Broken(), interval_s=30, sleep=_noop, clock=lambda: NOW)
    await loop.run(max_beats=2)
    assert ctx.heartbeat.failures == 2


async def _noop(_delay: float) -> None:
    return None


def test_watchdog_expiry() -> None:
    watchdog = Watchdog(NOW, active_deadline_s=60, lead_s=30)
    assert watchdog.expired(NOW + timedelta(seconds=29)) is False
    assert watchdog.expired(NOW + timedelta(seconds=30)) is True


def test_health_paths() -> None:
    state = HealthState(ready=False)
    status, _content_type, body = render_path("/healthz", state, lambda: "m")
    assert (status, body) == (200, '{"status":"ok"}')
    status, _content_type, body = render_path("/readyz", state, lambda: "m")
    assert status == 503
    state.ready = True
    status, _content_type, _body = render_path("/readyz", state, lambda: "m")
    assert status == 200
    status, _content_type, body = render_path("/metrics", state, lambda: "# HELP x y\n")
    assert status == 200
    assert "# HELP" in body


async def test_context_checkpoint_roundtrip(ctx) -> None:
    from tidal_runtime.handlers.code_dev.handler import CodeDevHandler

    handler = CodeDevHandler()
    params = handler.validate_params(ctx.task.params)
    result = await handler.run(ctx, params)
    assert result.status.value == "succeeded"
    assert ctx.checkpoint_step >= 2