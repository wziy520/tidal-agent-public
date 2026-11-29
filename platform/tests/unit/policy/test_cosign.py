"""Cosign key-mode verification for signed policy bundles."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from services.policy.bundle import (
    BundleRejected,
    PolicyBundle,
    PolicyData,
    bundle_digest,
    verify_bundle,
)
from services.policy.cosign import (
    ENV_PUBLIC_KEY,
    CosignKeyVerifier,
    bundle_signing_payload,
    load_cosign_verifier,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _signed(ed25519_key, *, tamper: bool = False) -> PolicyBundle:
    data = PolicyData(allowed_tools=frozenset({"git"}))
    digest = bundle_digest("v1", "package tidal", data)
    bundle = PolicyBundle(
        version="v1",
        digest=digest,
        signed=True,
        issued_at=NOW - timedelta(minutes=5),
        rego="package tidal",
        data=data,
    )
    payload = bundle_signing_payload(bundle)
    signature = (
        ed25519_key.sign(payload)
        if isinstance(ed25519_key, ed25519.Ed25519PrivateKey)
        else ed25519_key.sign(payload, ec.ECDSA(hashes.SHA256()))
    )
    if tamper:
        signature = bytes([signature[0] ^ 0xFF]) + signature[1:]
    return bundle.model_copy(update={"signature": base64.b64encode(signature).decode()})


def _public_pem(key) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def test_ed25519_bundle_verifies_and_tamper_is_rejected() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    verifier = CosignKeyVerifier(_public_pem(key))

    good = _signed(key)
    assert verifier.verify(good) is True
    verify_bundle(good, now=NOW, verifier=verifier)

    tampered = _signed(key, tamper=True)
    assert verifier.verify(tampered) is False
    with pytest.raises(BundleRejected):
        verify_bundle(tampered, now=NOW, verifier=verifier)


def test_ecdsa_p256_bundle_verifies() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    bundle = _signed(key)
    verifier = CosignKeyVerifier(_public_pem(key))
    assert verifier.verify(bundle) is True


def test_digest_change_breaks_signature() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    verifier = CosignKeyVerifier(_public_pem(key))
    bundle = _signed(key)
    changed = bundle.model_copy(update={"rego": "package other"})
    assert verifier.verify(changed) is False


def test_malformed_signature_and_key_are_rejected() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    verifier = CosignKeyVerifier(_public_pem(key))
    bundle = _signed(key)
    assert verifier.verify(bundle.model_copy(update={"signature": "!!!"})) is False
    with pytest.raises(ValueError):
        CosignKeyVerifier(b"not a key")


def test_loader_reads_inline_key_and_is_absent_by_default() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = _public_pem(key).decode()
    assert load_cosign_verifier({}) is None
    verifier = load_cosign_verifier({ENV_PUBLIC_KEY: pem})
    assert verifier is not None and verifier.verify(_signed(key)) is True