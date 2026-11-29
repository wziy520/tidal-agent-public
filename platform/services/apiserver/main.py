"""Uvicorn entry point for the API server.

The process assembly selects PG-backed enterprise repositories (org, leases,
anchors) and enables Merkle anchoring on the live audit write path.  An
engine object is created without connecting, so importing this module stays
side-effect free.
"""

from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from services.apiserver.app import create_app
from services.apiserver.distributor_client import RemoteDistributor
from services.apiserver.settings import APISettings
from tidal.adapters.pg import create_engine, create_session_factory
from tidal.adapters.vault_crypto import RedisJitTokenRegistry


def _redis_client(settings: APISettings):
    if not settings.redis_url:
        return None
    from redis import asyncio as redis_asyncio

    return redis_asyncio.from_url(settings.redis_url, decode_responses=True)


def _jit_token_registry(settings: APISettings):
    """Persist JIT token bindings when Redis is configured (audit P2-8)."""

    if not settings.redis_url:
        return None
    from redis import asyncio as redis_asyncio

    return RedisJitTokenRegistry(
        redis_asyncio.from_url(settings.redis_url, decode_responses=True)
    )


def build_app(settings: APISettings | None = None) -> FastAPI:
    settings = settings or APISettings()
    session_factory = None
    if settings.pg_dsn:
        session_factory = create_session_factory(create_engine(settings.pg_dsn))
    redis = _redis_client(settings)
    bundle = None
    if session_factory is not None and redis is not None:
        from services.wiring.production import build_pg_api_bundle

        bundle = build_pg_api_bundle(
            settings, session_factory=session_factory, redis=redis
        )
    distributor = None
    if settings.distributor_url:
        distributor = RemoteDistributor(
            settings.distributor_url, settings.distributor_service_token
        )
    return create_app(
        settings,
        bundle,
        session_factory=session_factory,
        anchor_audit_writes=True,
        jit_token_registry=_jit_token_registry(settings),
        redis=redis,
        distributor=distributor,
    )


app = build_app()


def main() -> None:  # pragma: no cover - process entry point
    uvicorn.run(
        "services.apiserver.main:app",
        host="0.0.0.0",
        port=8000,
        log_level="info",
    )


if __name__ == "__main__":  # pragma: no cover
    main()