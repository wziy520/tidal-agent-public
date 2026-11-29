"""Policy service entry point and application factory."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI

from services.policy.bundle import BundleStore, PolicyBundle, SignatureVerifier
from services.policy.client import PolicyClient
from services.policy.cosign import load_cosign_verifier
from services.policy.metrics import PolicyMetrics
from services.policy.pdp import OpaStylePDP
from services.policy.routes import create_router
from services.policy.settings import PolicySettings

ReadyCheck = Callable[[], bool]


def create_app(
    settings: PolicySettings | None = None,
    *,
    client: PolicyClient | None = None,
    metrics: PolicyMetrics | None = None,
    verifier: SignatureVerifier | None = None,
) -> FastAPI:
    settings = settings or PolicySettings()
    metrics = metrics or PolicyMetrics()
    store = _load_bundle_store(settings, verifier)
    policy_client = client or PolicyClient(
        OpaStylePDP(store),
        mode=settings.policy_mode,
        cache_ttl_s=settings.policy_cache_ttl_s,
        fail_mode=settings.policy_fail_mode,
        metrics=metrics,
        bundle_store=store,
    )
    ready = _readiness(store, settings)
    app = FastAPI(title="tidal-policy", version="0.1.0")
    app.state.policy_client = policy_client
    app.state.bundle_store = store
    app.state.metrics = metrics
    app.include_router(
        create_router(
            policy_client,
            metrics=metrics,
            ready=ready,
            service_token=settings.policy_service_token,
        )
    )
    return app


def _load_bundle_store(
    settings: PolicySettings, verifier: SignatureVerifier | None
) -> BundleStore:
    store = BundleStore()
    path = settings.policy_bundle_path.strip()
    if not path:
        return store
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    bundle = PolicyBundle.model_validate(payload)
    store.install(
        bundle,
        now=datetime.now(UTC),
        verifier=verifier,
        max_age_s=settings.policy_bundle_max_age_s,
        require_signature=settings.policy_require_signature,
    )
    return store


def _readiness(store: BundleStore, settings: PolicySettings) -> ReadyCheck:
    def check() -> bool:
        bundle = store.current
        if bundle is None:
            return True
        age = store.age_s(datetime.now(UTC)) or 0.0
        if settings.policy_require_signature and not bundle.signed:
            return False
        return age <= settings.policy_bundle_max_age_s

    return check


def main() -> None:  # pragma: no cover - process entry point
    import uvicorn

    settings = PolicySettings()
    uvicorn.run(
        create_app(settings, verifier=load_cosign_verifier()),
        host="0.0.0.0",
        port=settings.policy_service_port,
    )


if __name__ == "__main__":  # pragma: no cover
    main()