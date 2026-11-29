"""E2-T4: egress gateway FQDN/SNI allowlist, DoH/DoT, DLP and fail-closed audit."""

from __future__ import annotations

import pytest

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.policy import EgressPolicyEngine, EgressRequest
from tidal.sovereignty import SovereigntyError


class Resolver:
    def __init__(self, mapping: dict[str, tuple[str, ...]], *, flip: bool = False) -> None:
        self.mapping = mapping
        self.flip = flip
        self.calls: dict[str, int] = {}

    async def resolve(self, host: str) -> tuple[str, ...]:
        count = self.calls.get(host, 0) + 1
        self.calls[host] = count
        if self.flip and count > 1:
            return ("10.99.99.99",)
        return self.mapping.get(host, ())


class AuditSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.events: list = []

    async def append(self, event) -> None:
        if self.fail:
            raise RuntimeError("audit unavailable")
        self.events.append(event)


def settings(**overrides) -> EgressGatewaySettings:
    values = {
        "sovereignty_profile": "airgap_b",
        "egress_fqdn_allowlist": ".corp.internal,.example.com",
        "egress_sni_allowlist": ".corp.internal,.example.com",
        "egress_allowed_methods": "GET,POST",
        "egress_allowed_ports": "443",
        "egress_allowed_path_prefixes": "/v1,/files",
    }
    values.update(overrides)
    return EgressGatewaySettings(**values)


def engine(
    mapping: dict[str, tuple[str, ...]] | None = None,
    *,
    sink: AuditSink | None = None,
    flip: bool = False,
    **overrides,
) -> tuple[EgressPolicyEngine, AuditSink, Resolver]:
    sink = sink or AuditSink()
    resolver = Resolver(
        mapping
        or {
            "llm.corp.internal": ("10.20.41.10",),
            "files.example.com": ("203.0.113.10",),
        },
        flip=flip,
    )
    return (
        EgressPolicyEngine(settings(**overrides), resolver=resolver, audit_sink=sink),
        sink,
        resolver,
    )


def request(**overrides) -> EgressRequest:
    values = {
        "uid": "u-1",
        "tenant_id": "tenant-1",
        "task_id": "task-1",
        "method": "POST",
        "url": "https://llm.corp.internal/v1/chat/completions",
        "body": b"hello",
    }
    values.update(overrides)
    return EgressRequest(**values)


async def test_internal_fqdn_allowed_and_audited() -> None:
    gateway, sink, resolver = engine()
    decision = await gateway.decide(request())
    assert decision.allowed is True
    assert decision.reason == "allowed"
    assert resolver.calls["llm.corp.internal"] >= 2
    assert sink.events[-1].decision == "allow"
    assert sink.events[-1].host == "llm.corp.internal"
    assert sink.events[-1].resolved_ips == ("10.20.41.10",)


async def test_external_fqdn_not_allowlisted_denied() -> None:
    gateway, sink, _ = engine()
    decision = await gateway.decide(request(url="https://api.openai.com/v1/chat"))
    assert decision.allowed is False
    assert decision.reason == "fqdn_not_allowlisted"
    assert decision.layer == "L3"
    assert sink.events[-1].decision == "deny"


async def test_airgap_a_rejects_external_even_if_allowlisted() -> None:
    gateway, _, _ = engine(sovereignty_profile="airgap_a")
    decision = await gateway.decide(request(url="https://files.example.com/v1/x"))
    assert decision.allowed is False
    assert decision.reason == "airgap_violation"


async def test_direct_ip_denied() -> None:
    gateway, _, _ = engine(egress_fqdn_allowlist="10.0.0.0/8")
    decision = await gateway.decide(request(url="https://10.0.0.5/v1/x"))
    assert decision.allowed is False
    assert decision.reason == "direct_ip_denied"


async def test_dns_over_https_and_tls_blocked() -> None:
    gateway, _, _ = engine()
    doh = await gateway.decide(request(url="https://llm.corp.internal/dns-query?a=b"))
    assert doh.allowed is False
    assert doh.reason in {"doh_dot_denied", "path_not_allowed"}
    dot = await gateway.decide(request(url="https://llm.corp.internal:853/"))
    assert dot.allowed is False
    assert dot.reason == "port_not_allowed"


async def test_doh_host_denied() -> None:
    gateway, _, _ = engine(egress_fqdn_allowlist=".gstatic.com")
    decision = await gateway.decide(request(url="https://dns.google/resolve"))
    assert decision.allowed is False
    assert decision.reason == "doh_dot_denied"


async def test_private_resolution_for_external_host_denied() -> None:
    gateway, _, _ = engine({"files.example.com": ("10.20.30.5",)})
    decision = await gateway.decide(request(url="https://files.example.com/v1/x"))
    assert decision.allowed is False
    assert decision.reason == "private_target_denied"


async def test_metadata_resolution_denied() -> None:
    gateway, _, _ = engine({"files.example.com": ("169.254.169.254",)})
    decision = await gateway.decide(request(url="https://files.example.com/v1/x"))
    assert decision.allowed is False
    assert decision.reason == "metadata_denied"


async def test_toctou_second_resolution_mismatch_denied() -> None:
    gateway, _, _ = engine(
        {"files.example.com": ("203.0.113.10",)}, flip=True
    )
    decision = await gateway.decide(request(url="https://files.example.com/v1/x"))
    assert decision.allowed is False
    assert decision.reason == "toctou_mismatch"


async def test_sni_mismatch_denied() -> None:
    gateway, _, _ = engine()
    decision = await gateway.decide(
        request(sni="api.openai.com", url="https://llm.corp.internal/v1/x")
    )
    assert decision.allowed is False
    assert decision.reason == "sni_mismatch"


async def test_method_and_path_not_allowed() -> None:
    gateway, _, _ = engine(egress_allowed_methods="GET")
    method = await gateway.decide(request(method="POST"))
    assert method.allowed is False
    assert method.reason == "method_not_allowed"

    path = await gateway.decide(request(method="GET", url="https://llm.corp.internal/admin"))
    assert path.allowed is False
    assert path.reason == "path_not_allowed"


async def test_dlp_blocks_secret_exfiltration() -> None:
    gateway, _, _ = engine()
    decision = await gateway.decide(
        request(body=b"-----BEGIN RSA PRIVATE KEY----- sk-abc")
    )
    assert decision.allowed is False
    assert decision.reason == "dlp_blocked"
    assert decision.dlp_findings


async def test_dlp_detects_cn_id_number() -> None:
    gateway, _, _ = engine()
    decision = await gateway.decide(
        request(body="身份证 11010519491231002X".encode())
    )
    assert decision.allowed is False
    assert "cn_id" in decision.dlp_findings


async def test_audit_failure_fails_closed() -> None:
    gateway, _, _ = engine(sink=AuditSink(fail=True))
    decision = await gateway.decide(request())
    assert decision.allowed is False
    assert decision.reason == "audit_unavailable"


async def test_request_body_size_limit() -> None:
    gateway, _, _ = engine(egress_max_request_bytes=4)
    decision = await gateway.decide(request(body=b"12345"))
    assert decision.allowed is False
    assert decision.reason == "request_too_large"


async def test_unknown_or_plain_http_scheme_denied() -> None:
    gateway, _, _ = engine()
    decision = await gateway.decide(request(url="ftp://llm.corp.internal/x"))
    assert decision.allowed is False
    assert decision.reason == "scheme_not_allowed"


def test_settings_reject_public_profile_values() -> None:
    with pytest.raises(ValueError):
        EgressGatewaySettings(sovereignty_profile="public")
    for mode in ("airgap_a", "airgap_b", "airgap_c"):
        assert settings(sovereignty_profile=mode).armed_profile().external_fallback is False
    with pytest.raises(SovereigntyError):
        EgressGatewaySettings(sovereignty_profile="airgap_b").require_audit_sink(None)