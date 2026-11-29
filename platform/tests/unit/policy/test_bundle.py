"""Bundle verification: unsigned, expired, stale, tampered and rollback."""

from __future__ import annotations

from datetime import timedelta

import pytest

from services.policy.bundle import (
    BundleRejected,
    BundleStore,
    PolicyData,
    bundle_digest,
    verify_bundle,
    version_key,
)
from tests.unit.policy.conftest import NOW, FakeVerifier, make_bundle


def test_install__valid_signed_bundle():
    store = BundleStore()
    bundle = make_bundle()
    verifier = FakeVerifier()
    store.install(bundle, now=NOW, verifier=verifier)
    assert store.current == bundle
    assert store.version == bundle.version
    assert store.digest == bundle.digest
    assert verifier.seen == [bundle.version]
    assert store.age_s(NOW) == 300.0


def test_unsigned_bundle__rejected_and_store_unchanged():
    store = BundleStore()
    with pytest.raises(BundleRejected, match="unsigned"):
        store.install(make_bundle(signed=False), now=NOW, verifier=FakeVerifier())
    assert store.current is None


def test_missing_verifier__rejected():
    with pytest.raises(BundleRejected, match="verifier"):
        verify_bundle(make_bundle(), now=NOW, verifier=None)


def test_invalid_signature__rejected():
    with pytest.raises(BundleRejected, match="signature"):
        verify_bundle(make_bundle(), now=NOW, verifier=FakeVerifier(False))


def test_expired_bundle__rejected():
    bundle = make_bundle(expires_at=NOW - timedelta(seconds=1))
    with pytest.raises(BundleRejected, match="expired"):
        verify_bundle(bundle, now=NOW, verifier=FakeVerifier())


def test_future_and_stale_bundle__rejected():
    future = make_bundle(issued_at=NOW + timedelta(hours=1))
    with pytest.raises(BundleRejected, match="future"):
        verify_bundle(future, now=NOW, verifier=FakeVerifier())
    stale = make_bundle(issued_at=NOW - timedelta(days=2))
    with pytest.raises(BundleRejected, match="stale"):
        verify_bundle(
            stale, now=NOW, verifier=FakeVerifier(), max_age_s=3600
        )


def test_digest_mismatch_or_missing__rejected():
    with pytest.raises(BundleRejected, match="missing"):
        verify_bundle(
            make_bundle(digest=""), now=NOW, verifier=FakeVerifier()
        )
    with pytest.raises(BundleRejected, match="mismatch"):
        verify_bundle(
            make_bundle(digest="0" * 64), now=NOW, verifier=FakeVerifier()
        )
    tampered = make_bundle()
    tampered_data = tampered.model_copy(
        update={"data": PolicyData(allowed_tools=frozenset({"x"}))}
    )
    with pytest.raises(BundleRejected, match="mismatch"):
        verify_bundle(tampered_data, now=NOW, verifier=FakeVerifier())


def test_rollback__rejected_but_forward_install_ok():
    store = BundleStore()
    store.install(make_bundle(version="2026.11.21-2"), now=NOW, verifier=FakeVerifier())
    with pytest.raises(BundleRejected, match="rollback"):
        store.install(
            make_bundle(version="2026.11.20-1"), now=NOW, verifier=FakeVerifier()
        )
    assert store.version == "2026.11.21-2"
    store.install(make_bundle(version="2026.11.22-3"), now=NOW, verifier=FakeVerifier())
    assert store.version == "2026.11.22-3"


def test_unsigned_allowed_when_signature_not_required():
    store = BundleStore()
    bundle = make_bundle(signed=False)
    store.install(
        bundle, now=NOW, require_signature=False, verifier=None
    )
    assert store.current == bundle


def test_version_key_and_data_defaults():
    assert version_key("2026.11.20-3") == (2026, 11, 20, 3)
    assert version_key("v1") == (1,)
    assert version_key("no-digits") == (0,)
    data = PolicyData()
    assert data.allowed_tools == frozenset()
    assert data.template_levels == {}
    assert bundle_digest("v1", "rego", data)


def test_store_without_bundle():
    store = BundleStore()
    assert store.version == "builtin"
    assert store.digest == ""
    assert store.age_s(NOW) is None
    assert store.data.allowed_tools == frozenset()