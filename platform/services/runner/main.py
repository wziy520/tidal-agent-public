"""Runner process entrypoint (``python -m services.runner.main``).

Production mode is the default and builds every dependency from PG, Redis, S3
and the Kubernetes API.  ``TIDAL_RUNNER_MODE=memory`` is an explicit developer
escape hatch; it is never selected implicitly.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import uvicorn
from fastapi import FastAPI

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator
from services.runner.config import RunnerSettings
from services.runner.drain import DrainController
from services.runner.heartbeat import HeartbeatService
from services.runner.jobs import JobControlService
from services.runner.presign import PresignService
from services.runner.workflow_host import load_runner_workflow_host
from services.wiring.production import (
    ProductionRunner,
    StaticNamespacePool,
    UnavailablePolicyClient,
    build_production_runtime,
)
from tidal.adapters.memory import MemoryTaskRepo
from tidal.errors import ValidationError

logger = logging.getLogger(__name__)

SERVICE_NAME = "tidal-runner"


def build_app(runtime: ProductionRunner) -> FastAPI:
    app = create_app(runtime.services)
    app.state.runtime = runtime
    return app


def build_memory_runner_services(  # pragma: no cover - dev-only path
    settings: RunnerSettings,
) -> RunnerServices:
    """Explicit developer assembly; never used when ``mode=production``."""

    from services.runner.repositories import MemoryRunMetadataRepo as _Meta
    from services.wiring.fakes import FakeJobLauncher, FakeK8s

    if not settings.dev_auth_secret:
        raise ValidationError("memory runner requires TIDAL_RUNNER_DEV_AUTH_SECRET")

    class _Redis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def setex(self, key: str, ttl: int, value: str) -> None:
            del ttl
            self.values[key] = value

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

        async def aclose(self) -> None:
            return None

    class _Presigner:
        async def presign_put(self, key: str, size: int, ttl_s: int) -> str:
            del size, ttl_s
            return f"https://artifacts.local/{key}"

        async def presign_get(self, key: str, ttl_s: int) -> str:
            del ttl_s
            return f"https://artifacts.local/{key}"

    meta = _Meta()
    redis = _Redis()
    tokens = TokenValidator(settings.dev_auth_secret)
    launcher = FakeJobLauncher(FakeK8s(), meta, lambda: datetime.now(UTC))
    return RunnerServices(
        heartbeat=HeartbeatService(redis, meta),
        token_validator=tokens,
        drain=DrainController(launcher, meta, redis),
        presign=PresignService(_Presigner()),
        job_control=JobControlService(launcher, meta),
        task_repo=MemoryTaskRepo(),
        ready_check=lambda: True,
        namespace_pool=StaticNamespacePool(),
        policy_client=UnavailablePolicyClient(),
        production=False,
    )


async def serve(settings: RunnerSettings | None = None) -> None:  # pragma: no cover
    settings = settings or RunnerSettings()
    logging.basicConfig(level=logging.INFO)
    if settings.mode == "memory":
        logger.warning("runner started in explicit memory mode (developer only)")
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(build_memory_runner_services(settings)),
                host="0.0.0.0",
                port=settings.port,
                log_level="info",
            )
        )
        await server.serve()
        return

    # Spec 13 §7 production wiring: load the validated WorkflowDef catalogue +
    # shared/domain step handlers.  The runner consumes them for routing and
    # workflow-aware gVisor classification; the sandboxed Job executes the DAG
    # through the same catalogue.
    workflow_host = load_runner_workflow_host(settings)
    runtime = build_production_runtime(
        settings,
        workflow_catalog=(
            workflow_host.catalog if workflow_host is not None else None
        ),
        workflow_handlers=(
            workflow_host.handlers if workflow_host is not None else None
        ),
    )
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(runtime), host="0.0.0.0", port=settings.port, log_level="info"
        )
    )
    await runtime.start()
    try:
        await server.serve()
    finally:
        await runtime.shutdown(grace_s=settings.drain_grace_s)


async def main() -> None:  # pragma: no cover - process entrypoint
    await serve(RunnerSettings())


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())