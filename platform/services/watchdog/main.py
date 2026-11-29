"""Watchdog process assembly (Spec 01 §3.5/§3.7)."""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import UTC, datetime

import redis.asyncio as redis_asyncio
import uvicorn

from services.scheduler.adapters.memory import RedisGateStateStore
from services.scheduler.ports import SystemClock
from services.watchdog.app import create_app
from services.watchdog.emergency import EmergencyDetector
from services.watchdog.gate import GateController
from services.watchdog.loop import WatchdogLoop
from services.watchdog.metrics import WatchdogMetrics
from services.watchdog.prometheus import PrometheusClient
from services.watchdog.publish import (
    EmergencyPublisher,
    RedisJsonEventSink,
    RedisNonceStore,
)
from tidal.config import TidalSettings

logger = logging.getLogger(__name__)

SERVICE_PORT = 8003


def build_loop(  # pragma: no cover - wiring
    settings: TidalSettings, redis: object, metrics: WatchdogMetrics
) -> WatchdogLoop:
    client = PrometheusClient(
        settings.prometheus_url,
        timeout_s=settings.prom_query_timeout_s,
        stale_after_s=settings.stale_after_s,
    )
    gate_store = RedisGateStateStore(redis)  # type: ignore[arg-type]
    return WatchdogLoop(
        settings,
        client,
        gate_store,
        GateController(settings, tp8_required=settings.tp8_gate_enabled),
        EmergencyDetector(settings),
        EmergencyPublisher(
            RedisJsonEventSink(redis),  # type: ignore[arg-type]
            RedisNonceStore(redis),  # type: ignore[arg-type]
            metrics=metrics,
        ),
        clock=SystemClock(),
        metrics=metrics,
    )


def build_checks(loop: WatchdogLoop, redis: object):  # pragma: no cover - wiring
    async def prometheus_ok() -> bool:
        return loop.ready(datetime.now(UTC))

    async def redis_ok() -> bool:
        return bool(await redis.ping())  # type: ignore[attr-defined]

    return {"prometheus": prometheus_ok, "redis": redis_ok}


async def main() -> None:  # pragma: no cover - process entrypoint
    logging.basicConfig(level=logging.INFO)
    settings = TidalSettings()
    metrics = WatchdogMetrics()
    redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)
    loop = build_loop(settings, redis, metrics)
    app = create_app("watchdog", build_checks(loop, redis), metrics=metrics)
    stop = asyncio.Event()

    def _request_stop(*_: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=SERVICE_PORT, log_level="info")
    )
    try:
        await asyncio.gather(loop.run_forever(stop), server.serve())
    finally:
        stop.set()
        await redis.aclose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())