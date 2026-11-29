"""Liveness, readiness and Prometheus endpoints (never enveloped)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    repos = request.app.state.repos
    settings = request.app.state.settings
    try:
        async with asyncio.timeout(settings.ready_timeout_s):
            checks = await repos.readiness.check()
    except Exception:  # noqa: BLE001 - probes report degradation, never crash
        checks = {"dependencies": False}
    ready = all(checks.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ok" if ready else "degraded", "checks": checks},
    )


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    payload = request.app.state.metrics.render()
    return Response(
        content=payload,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )