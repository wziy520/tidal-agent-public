"""Configuration parsing and startup readiness semantics."""

from __future__ import annotations

import pytest

from services.admissionwebhook.config import AdmissionWebhookSettings


def test_defaults_are_fail_closed() -> None:
    settings = AdmissionWebhookSettings.from_env({})
    policy = settings.policy()
    assert settings.port == 8443
    assert policy.require_digest is True
    assert policy.require_signature is False
    assert policy.scan_policy.require_scanned is True
    assert policy.scan_policy.max_critical == 0
    assert policy.scan_policy.max_high == 0
    assert "registry.internal" not in policy.allowed_registries
    assert settings.build_scan_source() is None
    assert settings.build_signature_verifier() is None


def test_env_parsing(tmp_path) -> None:
    key = tmp_path / "cosign.pub"
    key.write_text("public-key", encoding="utf-8")
    settings = AdmissionWebhookSettings.from_env(
        {
            "TIDAL_ADMISSION_PORT": "9443",
            "TIDAL_ADMISSION_HARBOR_URL": "https://harbor.corp.internal",
            "TIDAL_ADMISSION_HARBOR_AUTH": "Basic abc",
            "TIDAL_ADMISSION_HARBOR_PROJECT": "proxy",
            "TIDAL_ADMISSION_ALLOWED_REGISTRIES": "harbor.corp.internal,*.corp.internal",
            "TIDAL_ADMISSION_REQUIRE_SIGNATURE": "true",
            "TIDAL_ADMISSION_COSIGN_KEY_FILE": str(key),
            "TIDAL_ADMISSION_SCAN_MAX_MEDIUM": "5",
            "TIDAL_ADMISSION_EXEMPT_NAMESPACES": "kube-system,custom-system",
        }
    )
    assert settings.port == 9443
    assert settings.policy().allowed_registries == (
        "harbor.corp.internal",
        "*.corp.internal",
    )
    assert settings.policy().scan_policy.max_medium == 5
    assert settings.policy().exempt_namespaces == ("kube-system", "custom-system")
    assert settings.build_scan_source() is not None
    assert settings.build_signature_verifier() is not None
    assert settings.policy().require_signature is True


@pytest.mark.parametrize(
    "env",
    [
        {"TIDAL_ADMISSION_PORT": "0"},
        {"TIDAL_ADMISSION_TLS_CERT_FILE": "/tmp/cert.pem"},
        {"TIDAL_ADMISSION_REQUIRE_SIGNATURE": "true"},
        {"TIDAL_ADMISSION_HARBOR_TIMEOUT_S": "0"},
        {"TIDAL_ADMISSION_SCAN_CACHE_TTL_S": "-1"},
        {"TIDAL_ADMISSION_MAX_IMAGES": "0"},
        {"TIDAL_ADMISSION_REQUIRE_DIGEST": "maybe"},
    ],
)
def test_invalid_configuration_is_rejected(env: dict) -> None:
    with pytest.raises(ValueError):
        AdmissionWebhookSettings.from_env(env)


def test_scan_policy_override() -> None:
    settings = AdmissionWebhookSettings.from_env(
        {
            "TIDAL_ADMISSION_SCAN_REQUIRE_SCANNED": "false",
            "TIDAL_ADMISSION_SCAN_MAX_CRITICAL": "2",
            "TIDAL_ADMISSION_SCAN_ALLOWED_STATUSES": "Success,Stopped",
        }
    )
    policy = settings.scan_policy()
    assert policy.require_scanned is False
    assert policy.max_critical == 2
    assert policy.allowed_statuses == ("Success", "Stopped")