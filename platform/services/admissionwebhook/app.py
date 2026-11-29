"""FastAPI transport for the validating admission webhook."""

from __future__ import annotations

import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from services.admissionwebhook.metrics import AdmissionMetrics
from services.admissionwebhook.service import AdmissionService

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 4 * 1024 * 1024


def create_app(
    service: AdmissionService, metrics: AdmissionMetrics | None = None
) -> FastAPI:
    metrics = metrics or service.metrics or AdmissionMetrics()
    app = FastAPI(title="tidal-admission-webhook", docs_url=None, redoc_url=None)

    @app.post("/validate")
    async def validate(request: Request) -> Response:
        length = request.headers.get("content-length")
        if length is not None:
            try:
                size = int(length)
            except ValueError:
                return JSONResponse(
                    {"error": "invalid Content-Length"}, status_code=400
                )
            if size > MAX_BODY_BYTES:
                return JSONResponse(
                    {"error": "AdmissionReview body exceeds 4 MiB"},
                    status_code=413,
                )
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse(
                {"error": "AdmissionReview body exceeds 4 MiB"}, status_code=413
            )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.info("admission webhook received invalid JSON")
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        decision = await service.evaluate(payload)
        return JSONResponse(decision, status_code=200)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "admission-webhook"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        state = service.ready()
        return JSONResponse(
            {"status": "ok" if state["ready"] else "degraded", **state},
            status_code=200 if state["ready"] else 503,
        )

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(
            metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8"
        )

    return app