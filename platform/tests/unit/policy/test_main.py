"""Policy service startup: bundle loading and readiness semantics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from services.policy.bundle import BundleRejected, BundleStore
from services.policy.main import _readiness, create_app
from services.policy.settings import PolicySettings
from tests.unit.policy.conftest import NOW, FakeVerifier, make_bundle


def _write_bundle(tmp_path, bundle) -> str:
    path = tmp_path / "bundle.json"
    path.write_text(bundle.model_dump_json(), encoding="utf-8")
    return str(path)


def _live_bundle(**overrides):
    live_now = datetime.now(UTC)
    overrides.setdefault("issued_at", live_now - timedelta(minutes=5))
    overrides.setdefault("expires_at", live_now + timedelta(days=1))
    return make_bundle(**overrides)


@pytest.mark.asyncio
async def test_create_app_loads_signed_bundle(tmp_path):
    bundle = _live_bundle()
    settings = PolicySettings(
        policy_mode="enforce",
        policy_bundle_path=_write_bundle(tmp_path, bundle),
    )
    app = create_app(settings, verifier=FakeVerifier())
    assert app.state.bundle_store.version == bundle.version
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        ready = await http.get("/readyz")
    assert ready.status_code == 200


def test_create_app_rejects_unsigned_bundle(tmp_path):
    bundle = make_bundle(signed=False)
    settings = PolicySettings(policy_bundle_path=_write_bundle(tmp_path, bundle))
    with pytest.raises(BundleRejected, match="unsigned"):
        create_app(settings, verifier=FakeVerifier())


def test_create_app_allows_unsigned_when_not_required(tmp_path):
    bundle = _live_bundle(signed=False)
    settings = PolicySettings(
        policy_bundle_path=_write_bundle(tmp_path, bundle),
        policy_require_signature=False,
    )
    app = create_app(settings)
    assert app.state.bundle_store.version == bundle.version


def test_readiness__unsigned_or_stale_bundles_are_not_ready():
    store = BundleStore()
    unsigned = make_bundle(signed=False)
    store.install(unsigned, now=NOW, require_signature=False)
    assert _readiness(store, PolicySettings())() is False
    store_two = BundleStore()
    stale = make_bundle(issued_at=NOW - timedelta(days=2))
    store_two.install(
        stale, now=NOW, verifier=FakeVerifier(), max_age_s=10**9
    )
    settings = PolicySettings(policy_bundle_max_age_s=60)
    assert _readiness(store_two, settings)() is False
    empty = BundleStore()
    assert _readiness(empty, PolicySettings())() is True