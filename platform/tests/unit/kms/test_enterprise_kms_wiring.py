"""Iter4-A1: enterprise composition wires real KMS and Object Lock layers."""

from __future__ import annotations

import base64

import pytest

from services.apiserver.audit_anchor import MemoryWormStore  # import order: apiserver first
from services.wiring.enterprise import build_enterprise_services
from tests.conftest import FIXED_NOW
from tidal.adapters.kms import KmsAnchorSigner, KmsConfigError
from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.s3 import LayeredWormStore
from tidal.adapters.vault_lease import MemoryApprovalRepo
from tidal.config import TidalSettings

MASTER = base64.b64encode(bytes(range(32))).decode("ascii")


def _settings() -> TidalSettings:
    return TidalSettings(
        policy_mode="shadow",
        dev_auth_secret="enterprise-wiring-secret-0123456789",
    )


def _build(**overrides):
    return build_enterprise_services(
        _settings(),
        audit_repo=MemoryAuditRepo(),
        clock=lambda: FIXED_NOW,
        **overrides,
    )


def test_enterprise_signer_is_kms_backed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIDAL_KMS_PROVIDER", "local")
    monkeypatch.setenv("TIDAL_KMS_MASTER_KEY_B64", MASTER)
    monkeypatch.setenv("TIDAL_KMS_REQUIRE_EXTERNAL", "true")
    services = _build()
    signer = services.audit_anchor_service.signer
    assert isinstance(signer, KmsAnchorSigner)
    signature = signer.sign(b"anchor")
    assert signature.startswith("local:v1:")
    assert signer.verify(b"anchor", signature) is True


def test_enterprise_requires_kms_material_when_mandated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TIDAL_KMS_MASTER_KEY_B64", raising=False)
    monkeypatch.delenv("TIDAL_KMS_VAULT_ADDR", raising=False)
    monkeypatch.delenv("TIDAL_KMS_VAULT_TOKEN", raising=False)
    monkeypatch.setenv("TIDAL_KMS_PROVIDER", "local")
    monkeypatch.setenv("TIDAL_KMS_REQUIRE_EXTERNAL", "true")
    with pytest.raises(KmsConfigError):
        _build()


def test_enterprise_worm_is_layered_when_object_lock_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TIDAL_AUDIT_WORM_S3_ENDPOINT", "http://minio.corp.internal:9000")
    monkeypatch.setenv("TIDAL_AUDIT_WORM_ACCESS_KEY", "AK")
    monkeypatch.setenv("TIDAL_AUDIT_WORM_SECRET_KEY", "SK")
    services = _build()
    worm = services.audit_anchor_service.worm
    assert isinstance(worm, LayeredWormStore)
    assert isinstance(worm.primary, MemoryWormStore)
    assert type(worm.mirror).__name__ == "S3ObjectLockStore"


def test_enterprise_memory_mode_remains_explicit_without_object_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TIDAL_AUDIT_WORM_S3_ENDPOINT", raising=False)
    services = _build()
    assert type(services.audit_anchor_service.worm).__name__ == "MemoryWormStore"
    assert isinstance(services.approval_service.repo, MemoryApprovalRepo)