"""Watchdog health/readiness/metrics HTTP surface (Spec 01 §3.7)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

logger = logging.getLogger(__name__)

Check = Callable[[], Awaitable[bool]]


def create_app(
    service_name: str,
    checks: Mapping[str, Check],
    *,
    metrics: object | None = None,
) -> FastAPI:
    app = FastAPI(title=f"tidal-{service_name}", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": service_name}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        results: dict[str, bool] = {}
        for name, check in checks.items():
            try:
                results[name] = bool(await check())
            except Exception:
                logger.warning("readiness check failed", extra={"check": name}, exc_info=True)
                results[name] = False
        ready = all(results.values()) if results else True
        payload = {"status": "ok" if ready else "degraded", "checks": results}
        return JSONResponse(payload, status_code=200 if ready else 503)

    @app.get("/metrics")
    async def metrics_endpoint() -> PlainTextResponse:
        renderer = getattr(metrics, "render", None)
        text = renderer() if renderer is not None else b"# no metrics\n"
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    return app