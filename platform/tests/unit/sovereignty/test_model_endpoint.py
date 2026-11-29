"""E2-T5: model endpoint whitelist and offline startup self-checks."""

from __future__ import annotations

import pytest

from services.modelgateway.schemas import EndpointConfig, EndpointSet
from services.modelgateway.sovereignty_check import (
    DnsNegativeReport,
    guard_startup,
    negative_dns_check,
    validate_endpoints,
    validate_offline_env,
)
from tidal.sovereignty import SovereigntyError, default_profile


def endpoint_set(*urls: str, mock: bool = False) -> EndpointSet:
    endpoints = tuple(
        EndpointConfig(
            name=f"ep-{index}",
            base_url=url,
            models=(f"model-{index}",),
            mock=mock,
        )
        for index, url in enumerate(urls)
    )
    return EndpointSet(endpoints=endpoints)


OFFLINE_ENV = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "DO_NOT_TRACK": "1",
    "ANONYMIZED_TELEMETRY": "False",
}


def test_external_endpoint_refuses_startup() -> None:
    with pytest.raises(SovereigntyError) as excinfo:
        validate_endpoints(
            endpoint_set("https://api.openai.com/v1"), default_profile()
        )
    assert "api.openai.com" in str(excinfo.value)
    assert excinfo.value.code == "sovereignty_violation"


def test_internal_endpoint_passes() -> None:
    validate_endpoints(
        endpoint_set("https://llm.corp.internal/v1", "http://llm2.corp.internal:8443"),
        default_profile(),
    )


def test_mock_endpoint_passes_without_network() -> None:
    validate_endpoints(endpoint_set("mock://local", mock=True), default_profile())


def test_offline_environment_is_mandatory() -> None:
    with pytest.raises(SovereigntyError, match="TRANSFORMERS_OFFLINE"):
        validate_offline_env({"HF_HUB_OFFLINE": "1"})
    with pytest.raises(SovereigntyError, match="ANONYMIZED_TELEMETRY"):
        validate_offline_env({**OFFLINE_ENV, "ANONYMIZED_TELEMETRY": "True"})
    validate_offline_env(OFFLINE_ENV)


def test_negative_dns_all_failing_is_healthy() -> None:
    report = negative_dns_check(
        ("api.openai.com", "huggingface.co", "pypi.org"),
        resolver=lambda _host: (),
    )
    assert report.passed is True
    assert report.resolved == ()
    assert len(report.checks) == 3


def test_any_external_resolution_blocks_ready() -> None:
    def resolver(host: str) -> tuple[str, ...]:
        return ("93.184.216.34",) if host == "pypi.org" else ()

    report = negative_dns_check(
        ("api.openai.com", "pypi.org"), resolver=resolver
    )
    assert report.passed is False
    assert report.resolved == ("pypi.org",)
    with pytest.raises(SovereigntyError, match="external DNS resolved"):
        report.require_passed()


def test_startup_guard_runs_all_checks() -> None:
    report = guard_startup(
        endpoint_set=endpoint_set("https://llm.corp.internal/v1"),
        profile=default_profile("airgap_b"),
        environ=OFFLINE_ENV,
        resolver=lambda _host: (),
        negative_hosts=("api.openai.com", "huggingface.co", "pypi.org"),
    )
    assert report.passed is True
    assert report.endpoint_names == ("ep-0",)
    assert report.dns.passed is True


def test_startup_guard_fails_when_dns_resolves() -> None:
    with pytest.raises(SovereigntyError, match="external DNS resolved"):
        guard_startup(
            endpoint_set=endpoint_set("https://llm.corp.internal/v1"),
            profile=default_profile("airgap_a"),
            environ=OFFLINE_ENV,
            resolver=lambda _host: ("1.1.1.1",),
        )


def test_startup_guard_rejects_external_endpoint_before_ready() -> None:
    with pytest.raises(SovereigntyError):
        guard_startup(
            endpoint_set=endpoint_set("https://api.openai.com/v1"),
            profile=default_profile(),
            environ=OFFLINE_ENV,
            resolver=lambda _host: (),
        )


def test_report_model_is_frozen() -> None:
    report = DnsNegativeReport(checks=(), resolved=(), passed=True)
    with pytest.raises(ValueError):
        report.passed = False  # type: ignore[misc]