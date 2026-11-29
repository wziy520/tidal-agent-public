"""Iter4-A1: real KMS signing, envelope DEKs, rotation and tamper rejection."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from tidal.adapters.kms import (
    KmsAnchorSigner,
    KmsConfigError,
    KmsIntegrityError,
    KmsUnavailableError,
    LocalEnvelopeKMS,
    VaultTransitKMS,
    build_anchor_signer,
    build_signing_kms,
    kms_settings_from_env,
)

MASTER = bytes(range(32))
KEY_REF = "kms://tidal/audit-merkle"


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def test_local_kms_sign_verify_roundtrip() -> None:
    kms = LocalEnvelopeKMS(MASTER)
    signature = kms.sign(KEY_REF, b"merkle-root")
    assert signature.startswith("local:v1:")
    assert kms.verify(KEY_REF, b"merkle-root", signature) is True


def test_local_kms_rejects_tampered_payload_and_signature() -> None:
    kms = LocalEnvelopeKMS(MASTER)
    signature = kms.sign(KEY_REF, b"merkle-root")
    assert kms.verify(KEY_REF, b"merkle-root-tampered", signature) is False
    tampered = signature[:-2] + ("00" if not signature.endswith("00") else "11")
    assert kms.verify(KEY_REF, b"merkle-root", tampered) is False
    assert kms.verify("kms://other", b"merkle-root", signature) is False
    assert kms.verify(KEY_REF, b"merkle-root", "not-a-signature") is False


def test_local_kms_wrong_master_key_cannot_verify() -> None:
    signature = LocalEnvelopeKMS(MASTER).sign(KEY_REF, b"payload")
    other = LocalEnvelopeKMS(bytes(reversed(MASTER)))
    assert other.verify(KEY_REF, b"payload", signature) is False


def test_local_kms_rejects_bad_master_key() -> None:
    with pytest.raises(KmsConfigError):
        LocalEnvelopeKMS(b"short")


def test_local_kms_rewrapped_dek_is_authenticated() -> None:
    kms = LocalEnvelopeKMS(MASTER)
    kms.sign(KEY_REF, b"payload")
    with pytest.raises(KmsIntegrityError):
        kms.unwrap_for_test(KEY_REF, 1, b"\x01" + b"\x00" * 40)


def test_local_kms_rotation_keeps_old_signatures_verifiable(tmp_path: Path) -> None:
    state = tmp_path / "kms-state.json"
    kms = LocalEnvelopeKMS(MASTER, state_path=state)
    old = kms.sign(KEY_REF, b"day-1")
    assert kms.active_version(KEY_REF) == 1
    assert kms.rotate(KEY_REF) == 2
    new = kms.sign(KEY_REF, b"day-2")
    assert new.startswith("local:v2:")
    assert old.startswith("local:v1:")
    assert kms.verify(KEY_REF, b"day-1", old) is True
    assert kms.verify(KEY_REF, b"day-2", new) is True
    assert kms.verify(KEY_REF, b"day-2", old) is False
    assert state.stat().st_mode & 0o777 == 0o600


def test_local_kms_state_survives_restart(tmp_path: Path) -> None:
    state = tmp_path / "kms-state.json"
    first = LocalEnvelopeKMS(MASTER, state_path=state)
    signature = first.sign(KEY_REF, b"anchor")
    first.rotate(KEY_REF)
    second = LocalEnvelopeKMS(MASTER, state_path=state)
    assert second.active_version(KEY_REF) == 2
    assert second.verify(KEY_REF, b"anchor", signature) is True


def test_local_kms_tampered_state_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "kms-state.json"
    kms = LocalEnvelopeKMS(MASTER, state_path=state)
    kms.sign(KEY_REF, b"anchor")
    document = json.loads(state.read_text())
    wrapped = document["keys"][KEY_REF]["versions"]["1"]
    raw = bytearray(base64.b64decode(wrapped))
    raw[-1] ^= 0xFF
    document["keys"][KEY_REF]["versions"]["1"] = _b64(bytes(raw))
    state.write_text(json.dumps(document))
    restarted = LocalEnvelopeKMS(MASTER, state_path=state)
    with pytest.raises(KmsIntegrityError):
        restarted.sign(KEY_REF, b"anchor")
    assert restarted.verify(KEY_REF, b"anchor", "local:v1:" + "0" * 64) is False


def test_local_kms_corrupt_state_is_not_silently_replaced(tmp_path: Path) -> None:
    state = tmp_path / "kms-state.json"
    state.write_text("{not-json")
    with pytest.raises(KmsIntegrityError):
        LocalEnvelopeKMS(MASTER, state_path=state)


class VaultHandler:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.key_exists = False
        self.valid_signatures = {"vault:v1:good"}
        self.latest_version = 1

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["X-Vault-Token"] == "vault-token"
        path = request.url.path
        if request.method == "GET" and path.endswith("/keys/tidal-audit-merkle"):
            if not self.key_exists:
                return httpx.Response(404, json={"errors": ["not found"]})
            return httpx.Response(
                200, json={"data": {"latest_version": self.latest_version, "type": "ed25519"}}
            )
        if request.method == "POST" and path.endswith("/keys/tidal-audit-merkle"):
            self.key_exists = True
            return httpx.Response(204)
        if path.endswith("/sign/tidal-audit-merkle"):
            return httpx.Response(200, json={"data": {"signature": "vault:v1:good"}})
        if path.endswith("/verify/tidal-audit-merkle"):
            body = json.loads(request.content)
            valid = body["signature"] in self.valid_signatures
            return httpx.Response(200, json={"data": {"valid": valid}})
        if path.endswith("/keys/tidal-audit-merkle/rotate"):
            self.latest_version += 1
            return httpx.Response(204)
        return httpx.Response(500, json={"errors": ["unexpected"]})


def _vault(handler: VaultHandler) -> VaultTransitKMS:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return VaultTransitKMS(
        "https://vault.corp.internal:8200",
        "vault-token",
        client=client,
        key_name="tidal-audit-merkle",
    )


def test_vault_transit_creates_key_signs_and_verifies() -> None:
    handler = VaultHandler()
    kms = _vault(handler)
    signature = kms.sign(kms.key_ref, b"payload")
    assert signature == "vault:v1:good"
    assert kms.verify(kms.key_ref, b"payload", signature) is True
    assert kms.verify(kms.key_ref, b"payload", "vault:v1:bad") is False
    assert any(request.method == "POST" and "/keys/" in request.url.path for request in handler.requests)


def test_vault_transit_rotation_reports_new_version() -> None:
    handler = VaultHandler()
    handler.key_exists = True
    kms = _vault(handler)
    assert kms.rotate(kms.key_ref) == 2
    assert kms.active_version(kms.key_ref) == 2


def test_vault_transit_network_failure_is_fail_closed() -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("vault down")

    client = httpx.Client(transport=httpx.MockTransport(explode))
    kms = VaultTransitKMS("https://vault.corp.internal:8200", "token", client=client)
    with pytest.raises(KmsUnavailableError):
        kms.sign(kms.key_ref, b"payload")
    assert kms.verify(kms.key_ref, b"payload", "vault:v1:x") is False


def test_vault_transit_requires_config() -> None:
    with pytest.raises(KmsConfigError):
        VaultTransitKMS("", "token")
    with pytest.raises(KmsConfigError):
        VaultTransitKMS("https://vault", "")
    with pytest.raises(KmsConfigError):
        VaultTransitKMS("https://vault", "token", key_name="../escape")


def test_signer_adapter_exposes_anchor_protocol() -> None:
    kms = LocalEnvelopeKMS(MASTER)
    signer = KmsAnchorSigner(kms, key_ref=KEY_REF, signer_id="merkle-signer")
    signature = signer.sign(b"payload")
    assert signer.key_ref == KEY_REF
    assert signer.verify(b"payload", signature) is True
    assert signer.verify(b"other", signature) is False


def test_factory_dev_fallback_is_envelope_kms() -> None:
    signer = build_anchor_signer(environ={}, dev_secret="dev-secret-0123456789")
    signature = signer.sign(b"payload")
    assert signature.startswith("local:v1:")
    assert signer.verify(b"payload", signature) is True
    assert signer.key_ref == KEY_REF


def test_factory_requires_external_configuration_when_mandated() -> None:
    with pytest.raises(KmsConfigError):
        build_anchor_signer(
            environ={"TIDAL_KMS_REQUIRE_EXTERNAL": "true"},
            dev_secret="dev-secret-0123456789",
        )


def test_factory_uses_base64_master_key_and_state_path(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    environ = {
        "TIDAL_KMS_PROVIDER": "local",
        "TIDAL_KMS_MASTER_KEY_B64": _b64(MASTER),
        "TIDAL_KMS_STATE_PATH": str(state),
        "TIDAL_MERKLE_SIGNING_KEY_REF": "kms://tidal/custom",
    }
    signer = build_anchor_signer(environ=environ)
    assert signer.key_ref == "kms://tidal/custom"
    signature = signer.sign(b"payload")
    assert state.exists()
    again = build_anchor_signer(environ=environ)
    assert again.verify(b"payload", signature) is True


def test_factory_vault_provider_requires_addr_and_token() -> None:
    with pytest.raises(KmsConfigError):
        build_signing_kms(kms_settings_from_env({"TIDAL_KMS_PROVIDER": "vault"}))
    settings = kms_settings_from_env(
        {
            "TIDAL_KMS_PROVIDER": "vault",
            "TIDAL_KMS_VAULT_ADDR": "https://vault.corp.internal:8200",
            "TIDAL_KMS_VAULT_TOKEN": "token",
        }
    )
    kms = build_signing_kms(settings)
    assert isinstance(kms, VaultTransitKMS)
    assert kms.key_ref == "vault://transit/tidal-audit-merkle"


def test_factory_rejects_unknown_provider() -> None:
    with pytest.raises(KmsConfigError):
        build_signing_kms(kms_settings_from_env({"TIDAL_KMS_PROVIDER": "magic"}))