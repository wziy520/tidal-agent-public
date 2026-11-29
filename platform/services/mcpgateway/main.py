"""FastAPI application for the MCP gateway (port 8005)."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from services.mcpgateway.bootstrap import build_default_service
from services.mcpgateway.config import McpGatewaySettings
from services.mcpgateway.metrics import GatewayMetrics
from services.mcpgateway.routes import install_routes
from services.mcpgateway.service import McpGatewayService


def create_app(
    settings: McpGatewaySettings | None = None,
    *,
    service: McpGatewayService | None = None,
    **components,
) -> FastAPI:
    settings = settings or McpGatewaySettings()
    metrics = components.get("metrics") or GatewayMetrics()
    owned_client: httpx.AsyncClient | None = None
    owned_resources: tuple[object, ...] = ()
    if service is None:
        built = build_default_service(settings, metrics=metrics, **components)
        service = built.service
        owned_client = built.owned_client
        owned_resources = built.resources

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ANN202, ARG001
        yield
        if owned_client is not None:
            await owned_client.aclose()
        for resource in owned_resources:
            close = getattr(resource, "dispose", None) or getattr(
                resource, "aclose", None
            )
            if close is not None:
                await close()

    app = FastAPI(title="tidal-mcp-gateway", version="0.1.0", lifespan=lifespan)
    app.state.service = service
    app.state.settings = settings
    app.state.metrics = metrics
    install_routes(app)
    return app


app = create_app()