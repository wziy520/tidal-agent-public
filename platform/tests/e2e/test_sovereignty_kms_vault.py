"""Real Vault transit signing evidence for audit anchors (iter4-A1).

Gated by ``TIDAL_TEST_VAULT_ADDR``/``TIDAL_TEST_VAULT_TOKEN``.  The drill signs
Merkle anchor payloads with an Ed25519 key in Vault transit, verifies that a
tampered payload is rejected, and rotates the key while old signatures remain
valid.
"""

from __future__ import annotations

import os

import httpx
import pytest

from tidal.adapters.kms import build_anchor_signer

pytestmark = pytest.mark.skipif(
    not os.environ.get("TIDAL_TEST_VAULT_ADDR"),
    reason="set TIDAL_TEST_VAULT_ADDR to run the Vault transit drill",
)

ADDR = os.environ.get("TIDAL_TEST_VAULT_ADDR", "")
TOKEN = os.environ.get("TIDAL_TEST_VAULT_TOKEN", "root")


def _enable_transit() -> None:
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        response = client.post(
            f"{ADDR}/v1/sys/mounts/transit",
            headers={"X-Vault-Token": TOKEN},
            json={"type": "transit"},
        )
        assert response.status_code in (204, 400), response.text


def _signer():
    return build_anchor_signer(
        environ={
            "TIDAL_KMS_PROVIDER": "vault",
            "TIDAL_KMS_VAULT_ADDR": ADDR,
            "TIDAL_KMS_VAULT_TOKEN": TOKEN,
            "TIDAL_KMS_VAULT_KEY_NAME": "tidal-audit-merkle",
            "TIDAL_KMS_REQUIRE_EXTERNAL": "true",
        },
        signer_id="merkle-signer",
    )


def test_vault_transit_sign_verify_tamper_and_rotate() -> None:
    _enable_transit()
    signer = _signer()
    assert signer.key_ref == "vault://transit/tidal-audit-merkle"

    old_signature = signer.sign(b'{"root":"batch-1"}')
    assert old_signature.startswith("vault:v")
    assert signer.verify(b'{"root":"batch-1"}', old_signature) is True
    assert signer.verify(b'{"root":"batch-1-tampered"}', old_signature) is False
    assert signer.verify(b'{"root":"batch-1"}', "vault:v1:AAAA") is False

    assert signer.rotate() >= 2
    new_signature = signer.sign(b'{"root":"batch-2"}')
    assert new_signature != old_signature
    assert signer.verify(b'{"root":"batch-1"}', old_signature) is True
    assert signer.verify(b'{"root":"batch-2"}', new_signature) is True