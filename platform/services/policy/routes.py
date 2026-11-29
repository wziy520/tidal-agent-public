"""FastAPI routes for the policy service (internal decide + explain)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from services.policy.client import PolicyClient
from services.policy.metrics import PolicyMetrics
from tidal.authz import DecisionRequest, PolicyUnavailableError


def _ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": None}


def _error(code: str, message: str) -> dict[str, Any]:
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": message},
        "meta": None,
    }


class _PolicyRoutes:
    def __init__(
        self,
        client: PolicyClient,
        metrics: PolicyMetrics | None,
        ready: Callable[[], bool] | None,
        service_token: str,
    ) -> None:
        self._client = client
        self._metrics = metrics
        self._ready = ready
        self._service_token = service_token

    async def decide(self, payload: DecisionRequest, request: Request):
        _require_service_token(request, self._service_token)
        try:
            decision = await self._client.decide(payload)
        except PolicyUnavailableError as exc:
            return JSONResponse(
                status_code=503,
                content=_error("policy_unavailable", exc.message),
            )
        return _ok(decision.model_dump(mode="json"))

    async def explain(self, payload: DecisionRequest, request: Request):
        _require_service_token(request, self._service_token)
        try:
            explanation = await self._client.explain(payload)
        except PolicyUnavailableError as exc:
            return JSONResponse(
                status_code=503,
                content=_error("policy_unavailable", exc.message),
            )
        return _ok(explanation.model_dump(mode="json"))

    async def healthz(self):
        return _ok({"status": "ok"})

    async def readyz(self):
        is_ready = True if self._ready is None else self._ready()
        if not is_ready:
            return JSONResponse(
                status_code=503,
                content=_error("POLICY_NOT_READY", "policy bundle is not ready"),
            )
        return _ok({"status": "ready"})

    async def scrape(self):
        payload = b"" if self._metrics is None else self._metrics.render()
        return Response(content=payload, media_type="text/plain; version=0.0.4")


def create_router(
    client: PolicyClient,
    *,
    metrics: PolicyMetrics | None = None,
    ready: Callable[[], bool] | None = None,
    service_token: str = "",
) -> APIRouter:
    routes = _PolicyRoutes(client, metrics, ready, service_token)
    router = APIRouter()
    router.add_api_route(
        "/internal/v1/policy/decide", routes.decide, methods=["POST"]
    )
    router.add_api_route("/api/v1/policy/explain", routes.explain, methods=["POST"])
    router.add_api_route("/healthz", routes.healthz, methods=["GET"])
    router.add_api_route("/readyz", routes.readyz, methods=["GET"])
    router.add_api_route("/metrics", routes.scrape, methods=["GET"])
    return router


def _require_service_token(request: Request, expected: str) -> None:
    if not expected:
        return
    if request.headers.get("x-tidal-service-token") != expected:
        raise HTTPException(status_code=401, detail="service token required")