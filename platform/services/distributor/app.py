"""FastAPI application for the distributor service (port 8006)."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from services.distributor.changeset import ChangesetService
from services.distributor.config import DistributorSettings
from services.distributor.metrics import DistributorMetrics
from services.distributor.routes import build_router
from services.distributor.service import DistributorService
from tidal.errors import TidalError

logger = logging.getLogger(__name__)


def error_envelope(code: str, message: str) -> dict:
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": message},
        "meta": None,
    }


def create_app(
    service: DistributorService,
    settings: DistributorSettings,
    metrics: DistributorMetrics | None = None,
    changesets: ChangesetService | None = None,
    *,
    validator: object | None = None,
) -> FastAPI:
    metrics = metrics or DistributorMetrics()
    app = FastAPI(title="tidal-distributor", docs_url=None, redoc_url=None)
    app.state.service = service
    app.state.settings = settings
    app.state.metrics = metrics
    app.state.changesets = changesets
    app.state.downstream_tokens = validator
    app.include_router(build_router(service, settings, changesets, validator=validator))

    @app.exception_handler(TidalError)
    async def _tidal_error(_request: Request, exc: TidalError) -> JSONResponse:
        return JSONResponse(
            error_envelope(exc.code, exc.message), status_code=exc.http_status
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            error_envelope("validation_error", "invalid request"), status_code=400
        )

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "service": "distributor"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            ready = bool(await service.ready())
        except Exception:
            logger.warning("distributor readiness check failed", exc_info=True)
            ready = False
        return JSONResponse(
            {"status": "ok" if ready else "degraded"},
            status_code=200 if ready else 503,
        )

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(
            metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8"
        )

    return app