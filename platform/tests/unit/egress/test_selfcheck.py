"""Iter4-A1: egress startup self-check defaults ON and refuses unsafe startup."""

from __future__ import annotations

import pytest

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.main import create_app
from services.egressgateway.policy import EgressPolicyEngine
from services.egressgateway.selfcheck import (
    StartupReport,
    enforce_startup,
    run_startup_checks,
)
from tidal.errors import TidalError


class Resolver:
    def __init__(self, mapping: dict[str, tuple[str, ...]] | None = None) -> None:
        self.mapping = mapping or {}

    async def resolve(self, host: str) -> tuple[str, ...]:
        return self.mapping.get(host, ())


class Sink:
    async def append(self, event) -> None:
        return None


def settings(**overrides) -> EgressGatewaySettings:
    values = {
        "sovereignty_profile": "airgap_b",
        "egress_fqdn_allowlist": ".corp.internal",
        "egress_sni_allowlist": ".corp.internal",
        "egress_allowed_methods": "GET,HEAD,POST,CONNECT",
        "egress_allowed_ports": "443,8443",
        "egress_allowed_path_prefixes": "/",
        "egress_proxy_enabled": False,
    }
    values.update(overrides)
    return EgressGatewaySettings(**values)


async def test_startup_check_is_on_by_default() -> None:
    assert EgressGatewaySettings().egress_startup_check is True


async def test_safe_configuration_passes() -> None:
    report = await run_startup_checks(settings(), resolver=Resolver())
    assert isinstance(report, StartupReport)
    assert report.passed is True
    assert report.failures == ()
    assert enforce_startup(report) is report


async def test_external_allowlist_refuses_startup() -> None:
    report = await run_startup_checks(
        settings(egress_fqdn_allowlist=".corp.internal,api.openai.com"),
        resolver=Resolver(),
    )
    assert report.passed is False
    assert "external_fqdn_not_allowed" in report.failures
    with pytest.raises(TidalError):
        enforce_startup(report)


async def test_negative_dns_resolution_refuses_startup() -> None:
    report = await run_startup_checks(
        settings(),
        resolver=Resolver({"api.openai.com": ("93.184.216.34",)}),
    )
    assert report.passed is False
    assert "negative_dns_resolved" in report.failures
    assert "api.openai.com" in report.resolved_external


async def test_internet_proxy_is_rejected_in_airgap_b() -> None:
    report = await run_startup_checks(
        settings(egress_internet_proxy_enabled=True), resolver=Resolver()
    )
    assert "internet_proxy_forbidden" in report.failures


async def test_unsafe_flags_refuse_startup() -> None:
    report = await run_startup_checks(
        settings(
            egress_deny_doh_dot=False,
            egress_deny_direct_ip=False,
            egress_deny_private_targets=False,
            egress_audit_required=False,
        ),
        resolver=Resolver(),
    )
    assert "unsafe_egress_flags" in report.failures


async def test_airgap_c_external_allowlist_must_be_read_only() -> None:
    report = await run_startup_checks(
        settings(
            sovereignty_profile="airgap_c",
            egress_internet_proxy_enabled=True,
            egress_fqdn_allowlist=".corp.internal,pypi.org",
            egress_sni_allowlist=".corp.internal,pypi.org",
            egress_allowed_methods="GET,POST",
        ),
        resolver=Resolver(),
    )
    assert "external_allowlist_requires_read_only" in report.failures


async def test_airgap_c_read_only_external_allowlist_passes() -> None:
    report = await run_startup_checks(
        settings(
            sovereignty_profile="airgap_c",
            egress_internet_proxy_enabled=True,
            egress_fqdn_allowlist=".corp.internal,pypi.org",
            egress_sni_allowlist=".corp.internal,pypi.org",
            egress_allowed_methods="GET,HEAD",
        ),
        resolver=Resolver(),
    )
    assert report.passed is True


async def test_invalid_gateway_address_refuses_startup() -> None:
    report = await run_startup_checks(
        settings(egress_gateway_addr="not-a-hostport"), resolver=Resolver()
    )
    assert "invalid_gateway_addr" in report.failures


async def test_app_lifespan_refuses_to_start_on_failure() -> None:
    settings_obj = settings(
        egress_fqdn_allowlist=".corp.internal,api.openai.com",
        egress_startup_check=True,
    )
    engine = EgressPolicyEngine(settings_obj, resolver=Resolver(), audit_sink=Sink())
    app = create_app(
        settings=settings_obj,
        engine=engine,
        startup_resolver=Resolver(),
    )
    with pytest.raises(TidalError):
        async with app.router.lifespan_context(app):
            pass


async def test_app_lifespan_starts_on_safe_configuration() -> None:
    settings_obj = settings(egress_startup_check=True)
    engine = EgressPolicyEngine(settings_obj, resolver=Resolver(), audit_sink=Sink())
    app = create_app(settings=settings_obj, engine=engine, startup_resolver=Resolver())
    async with app.router.lifespan_context(app):
        assert app.state.startup_report.passed is True

async def test_wildcard_and_malformed_allowlists_fail() -> None:
    report = await run_startup_checks(
        settings(egress_fqdn_allowlist="*", egress_sni_allowlist="*"),
        resolver=Resolver(),
    )
    assert "allowlist_invalid" in report.failures


async def test_external_sni_refuses_startup_in_airgap_b() -> None:
    report = await run_startup_checks(
        settings(
            egress_fqdn_allowlist=".corp.internal",
            egress_sni_allowlist=".corp.internal,api.openai.com",
        ),
        resolver=Resolver(),
    )
    assert "external_fqdn_not_allowed" in report.failures


async def test_airgap_c_external_without_proxy_fails() -> None:
    report = await run_startup_checks(
        settings(
            sovereignty_profile="airgap_c",
            egress_internet_proxy_enabled=False,
            egress_fqdn_allowlist=".corp.internal,pypi.org",
            egress_sni_allowlist=".corp.internal,pypi.org",
            egress_allowed_methods="GET",
        ),
        resolver=Resolver(),
    )
    assert "external_fqdn_requires_proxy" in report.failures


async def test_invalid_ports_fail_closed() -> None:
    report = await run_startup_checks(
        settings(egress_allowed_ports="not-a-port"), resolver=Resolver()
    )
    assert "invalid_ports" in report.failures


async def test_invalid_gateway_without_port_fails() -> None:
    report = await run_startup_checks(
        settings(egress_gateway_addr="egress-gateway"), resolver=Resolver()
    )
    assert "invalid_gateway_addr" in report.failures


async def test_dns_resolver_exception_is_treated_as_blocked() -> None:
    class Exploding:
        async def resolve(self, host: str) -> tuple[str, ...]:
            raise OSError("resolver down")

    report = await run_startup_checks(settings(), resolver=Exploding())
    assert report.passed is True


def test_report_require_passed_raises_tidal_error() -> None:
    with pytest.raises(TidalError):
        StartupReport(passed=False, failures=("x",)).require_passed()


def test_parse_listen_rejects_invalid_and_accepts_valid() -> None:
    from services.egressgateway.selfcheck import parse_listen

    assert parse_listen("127.0.0.1:8443") == ("127.0.0.1", 8443)
    assert parse_listen(":9443") == ("0.0.0.0", 9443)
    with pytest.raises(TidalError):
        parse_listen("127.0.0.1")
    with pytest.raises(TidalError):
        parse_listen("127.0.0.1:notaport")


async def test_audit_path_is_used_by_default_engine(tmp_path) -> None:
    from services.egressgateway.audit import JsonlEgressAuditSink

    path = tmp_path / "audit.jsonl"
    app = create_app(
        settings=settings(egress_audit_path=str(path), egress_startup_check=False),
    )
    assert isinstance(app.state.engine.audit_sink, JsonlEgressAuditSink)
    assert app.state.engine.audit_sink.path == path


async def test_lifespan_starts_and_stops_proxy_listener() -> None:
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()
    settings_obj = settings(
        egress_startup_check=True,
        egress_proxy_enabled=True,
        egress_proxy_listen=f"127.0.0.1:{free_port}",
    )
    engine = EgressPolicyEngine(settings_obj, resolver=Resolver(), audit_sink=Sink())
    app = create_app(settings=settings_obj, engine=engine, startup_resolver=Resolver())
    async with app.router.lifespan_context(app):
        server = app.state.proxy_server
        assert server is not None
        assert server.sockets[0].getsockname()[1] == free_port
    assert app.state.proxy_server is None
