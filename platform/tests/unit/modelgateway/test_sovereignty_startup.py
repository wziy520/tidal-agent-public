"""Startup sovereignty self-check: endpoint allowlist, offline env and DNS probe.

These paths must fail closed: a single external endpoint, a missing offline
flag, or any positive DNS answer aborts gateway startup.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.modelgateway.sovereignty_check import (
    REQUIRED_OFFLINE_ENV,
    DnsCheck,
    DnsNegativeReport,
    OfflineEnvReport,
    SovereigntyStartupReport,
    guard_startup,
    negative_dns_check,
    validate_endpoints,
    validate_offline_env,
)
from tidal.sovereignty import SovereigntyError, default_profile

PROFILE = default_profile("airgap_b")
GOOD_ENV = dict(REQUIRED_OFFLINE_ENV)


def _endpoint(name: str, base_url: str, *, mock: bool = False):
    return SimpleNamespace(name=name, base_url=base_url, mock=mock)


def _endpoints(*items):
    return SimpleNamespace(endpoints=items)


def _no_dns(_host: str) -> tuple[str, ...]:
    return ()


def test_dns_check_resolved_reflects_addresses():
    assert DnsCheck(host="api.openai.com", addresses=("1.2.3.4",)).resolved is True
    assert DnsCheck(host="api.openai.com").resolved is False


def test_validate_offline_env_accepts_complete_environment():
    report = validate_offline_env(GOOD_ENV)
    assert report.passed is True
    assert report.missing == ()
    assert report.incorrect == ()


def test_validate_offline_env_reports_missing_and_incorrect():
    environ = dict(GOOD_ENV)
    environ.pop("DO_NOT_TRACK")
    environ["HF_HUB_OFFLINE"] = "0"
    with pytest.raises(SovereigntyError) as exc:
        validate_offline_env(environ)
    message = str(exc.value)
    assert "DO_NOT_TRACK" in message
    assert "HF_HUB_OFFLINE=0" in message


def test_validate_offline_env_reads_process_environment(monkeypatch):
    for key, value in GOOD_ENV.items():
        monkeypatch.setenv(key, value)
    assert validate_offline_env().passed is True


def test_offline_report_require_passed_raises_on_failure():
    report = OfflineEnvReport(missing=("DO_NOT_TRACK",), passed=False)
    with pytest.raises(SovereigntyError):
        report.require_passed()
    assert OfflineEnvReport(passed=True).require_passed().passed is True


def test_dns_report_require_passed_raises_on_external_answer():
    report = DnsNegativeReport(resolved=("api.openai.com",), passed=False)
    with pytest.raises(SovereigntyError) as exc:
        report.require_passed()
    assert "api.openai.com" in str(exc.value)
    assert DnsNegativeReport(passed=True).require_passed().passed is True


def test_startup_report_require_passed_raises_when_any_check_failed():
    report = SovereigntyStartupReport(
        profile_mode="airgap_b",
        endpoint_names=(),
        offline_env=OfflineEnvReport(passed=True),
        dns=DnsNegativeReport(passed=True),
        passed=False,
    )
    with pytest.raises(SovereigntyError):
        report.require_passed()


def test_validate_endpoints_accepts_internal_and_mock_endpoints():
    names = validate_endpoints(
        _endpoints(
            _endpoint("internal", "https://llm.corp.internal/v1"),
            _endpoint("local", "mock://local"),
            _endpoint("flagged", "https://ignored.example.com", mock=True),
        ),
        PROFILE,
    )
    assert names == ("internal", "local", "flagged")


def test_validate_endpoints_rejects_external_upstream():
    with pytest.raises(SovereigntyError) as exc:
        validate_endpoints(
            _endpoints(_endpoint("openai", "https://api.openai.com/v1")), PROFILE
        )
    assert "openai=https://api.openai.com/v1" in str(exc.value)


def test_negative_dns_check_passes_when_resolution_is_empty():
    report = negative_dns_check(["api.openai.com"], resolver=_no_dns)
    assert report.passed is True
    assert report.resolved == ()
    assert report.checks[0].host == "api.openai.com"


def test_negative_dns_check_treats_resolver_errors_as_success():
    def broken(_host: str) -> tuple[str, ...]:
        raise RuntimeError("resolver exploded")

    report = negative_dns_check(["pypi.org"], resolver=broken)
    assert report.passed is True
    assert report.checks[0].addresses == ()


def test_negative_dns_check_flags_any_positive_answer():
    report = negative_dns_check(["pypi.org"], resolver=lambda _host: ("93.184.216.34",))
    assert report.passed is False
    assert report.resolved == ("pypi.org",)


def test_guard_startup_passes_without_offline_env_requirement():
    report = guard_startup(
        endpoint_set=_endpoints(_endpoint("internal", "https://llm.corp.internal/v1")),
        profile=PROFILE,
        require_offline_env=False,
        resolver=_no_dns,
    )
    assert report.passed is True
    assert report.profile_mode == "airgap_b"
    assert report.endpoint_names == ("internal",)


def test_guard_startup_enforces_offline_environment():
    with pytest.raises(SovereigntyError):
        guard_startup(
            endpoint_set=_endpoints(_endpoint("internal", "https://llm.corp.internal/v1")),
            profile=PROFILE,
            environ={},
            resolver=_no_dns,
        )


def test_guard_startup_rejects_resolved_external_dns():
    with pytest.raises(SovereigntyError):
        guard_startup(
            endpoint_set=_endpoints(_endpoint("internal", "https://llm.corp.internal/v1")),
            profile=PROFILE,
            environ=GOOD_ENV,
            resolver=lambda _host: ("93.184.216.34",),
        )