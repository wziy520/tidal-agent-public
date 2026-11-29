"""Cosign key-mode bundle verifier (offline public key, no Fulcio/Rekor).

CI signs the canonical bundle JSON with ``cosign sign-blob --key ...`` and
attaches the base64 signature to :class:`PolicyBundle`.  Air-gapped clusters
pre-install the public key (``TIDAL_POLICY_COSIGN_PUBLIC_KEY`` or
``TIDAL_POLICY_COSIGN_PUBLIC_KEY_FILE``); a missing or invalid signature is
rejected by :func:`services.policy.bundle.verify_bundle`, so the policy
service fails closed at startup.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from collections.abc import Mapping
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, padding, rsa

from services.policy.bundle import PolicyBundle

ENV_PUBLIC_KEY = "TIDAL_POLICY_COSIGN_PUBLIC_KEY"
ENV_PUBLIC_KEY_FILE = "TIDAL_POLICY_COSIGN_PUBLIC_KEY_FILE"


def bundle_signing_payload(bundle: PolicyBundle) -> bytes:
    """Canonical bytes covered by the signature (same body as the digest)."""

    canonical = json.dumps(
        {
            "version": bundle.version,
            "rego": bundle.rego,
            "data": bundle.data.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return canonical.encode("utf-8")


class CosignKeyVerifier:
    """Verify a detached signature with a pre-provisioned public key."""

    def __init__(self, public_key_pem: bytes | str) -> None:
        material = (
            public_key_pem.encode("utf-8")
            if isinstance(public_key_pem, str)
            else public_key_pem
        )
        try:
            self._public_key = serialization.load_pem_public_key(material)
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid cosign public key PEM") from exc

    def verify(self, bundle: PolicyBundle) -> bool:
        if not bundle.signed or not bundle.signature:
            return False
        try:
            signature = base64.b64decode(bundle.signature, validate=True)
        except (binascii.Error, ValueError):
            return False
        payload = bundle_signing_payload(bundle)
        try:
            self._verify(payload, signature)
        except (InvalidSignature, ValueError, TypeError):
            return False
        return True

    def _verify(self, payload: bytes, signature: bytes) -> None:
        key = self._public_key
        if isinstance(key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
            key.verify(signature, payload)
        elif isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, payload, ec.ECDSA(hashes.SHA256()))
        elif isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, payload, padding.PKCS1v15(), hashes.SHA256())
        else:  # pragma: no cover - load_pem only returns supported key types
            raise ValueError("unsupported cosign public key type")


def load_cosign_verifier(
    environ: Mapping[str, str] | None = None,
) -> CosignKeyVerifier | None:
    """Return a verifier when a public key is configured, else ``None``."""

    env = os.environ if environ is None else environ
    inline = env.get(ENV_PUBLIC_KEY, "").strip()
    if inline:
        return CosignKeyVerifier(inline)
    path = env.get(ENV_PUBLIC_KEY_FILE, "").strip()
    if not path:
        return None
    return CosignKeyVerifier(Path(path).read_bytes())


__all__ = [
    "CosignKeyVerifier",
    "ENV_PUBLIC_KEY",
    "ENV_PUBLIC_KEY_FILE",
    "bundle_signing_payload",
    "load_cosign_verifier",
]