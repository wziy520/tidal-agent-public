"""Single-process dev stack: mount all six services under one uvicorn.

Memory adapters only (no PG/Redis/K8s).  The scheduler and watchdog loops run
as background tasks in the same event loop, and a small driver plays the role
of the Kubernetes controller so submitted tasks run to completion.

Endpoints (prefix per service):
``/apiserver`` ``/scheduler`` ``/runner`` ``/watchdog`` ``/modelgateway``
``/mcpgateway``; the root ``/healthz`` reports every mount.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from services.wiring.memory_stack import (
    DEFAULT_SECRET,
    MemoryStack,
    build_memory_stack,
    make_memory_settings,
)
from tidal.statemachine import TaskState

SERVICE_MOUNTS = (
    ("apiserver", "apiserver"),
    ("scheduler", "scheduler_app"),
    ("runner", "runner_app"),
    ("watchdog", "watchdog_app"),
    ("modelgateway", "modelgateway_app"),
    ("mcpgateway", "mcpgateway_app"),
)
DRIVER_INTERVAL_S = 2.0
RUN_SECONDS_BEFORE_SUCCESS = 8.0


class LiveClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _dev_settings():
    overrides: dict[str, Any] = {
        "dev_auth_secret": os.environ.get(
            "TIDAL_DEV_AUTH_SECRET", DEFAULT_SECRET
        )
    }
    for env_name, field in (
        ("TIDAL_SCHEDULE_INTERVAL_S", "schedule_interval_s"),
        ("TIDAL_WATCHDOG_INTERVAL_S", "watchdog_interval_s"),
    ):
        raw = os.environ.get(env_name)
        if raw:
            overrides[field] = int(raw)
    return make_memory_settings(**overrides)


def create_devstack() -> FastAPI:
    stack = build_memory_stack(
        settings=_dev_settings(), clock=LiveClock(), force_open=True
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(stack.watchdog_loop.run_forever(stop)),
            asyncio.create_task(stack.scheduler_loop.run_forever(stop)),
            asyncio.create_task(_runner_driver(stack, stop)),
        ]
        try:
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="tidal-devstack", version="0.1.0", lifespan=lifespan)
    for prefix, attribute in SERVICE_MOUNTS:
        app.mount(f"/{prefix}", getattr(stack, attribute))

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": "memory",
            "services": [name for name, _ in SERVICE_MOUNTS],
        }

    @app.get("/")
    async def index() -> JSONResponse:
        return JSONResponse(
            {
                "mode": "memory",
                "services": {name: f"/{name}/healthz" for name, _ in SERVICE_MOUNTS},
                "api": "/apiserver/api/v1",
            }
        )

    app.state.stack = stack
    return app


async def _runner_driver(stack: MemoryStack, stop: asyncio.Event) -> None:
    """Play the runner informer: admit -> run -> succeed after a short delay."""

    while not stop.is_set():
        now = datetime.now(UTC)
        admitted, _ = await stack.task_repo.list(None, TaskState.ADMITTED, 1, 100)
        for task in admitted:
            job = stack.k8s.job_for_task(task.id)
            if job is not None:
                await stack.reconciler.on_job_event("MODIFIED", job)
        running, _ = await stack.task_repo.list(None, TaskState.RUNNING, 1, 100)
        for task in running:
            started = task.started_at or now
            if (now - started).total_seconds() >= RUN_SECONDS_BEFORE_SUCCESS:
                await stack.write_manifest(task.id)
                await stack.complete_job(task.id, 0)
        await asyncio.sleep(DRIVER_INTERVAL_S)


app = create_devstack()