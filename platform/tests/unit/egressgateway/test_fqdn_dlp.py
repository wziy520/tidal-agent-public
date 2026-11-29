"""E2-T4 helpers: URL/DNS parsing edge cases and DLP patterns."""

from __future__ import annotations

import pytest

from services.egressgateway.dlp import redact, scan_bytes, scan_text
from services.egressgateway.fqdn import (
    DestinationError,
    SystemResolver,
    is_doh_dot,
    is_ip_literal,
    is_metadata_ip,
    is_private_or_link_local,
    normalize_host,
    parse_destination,
    pattern_matches,
    resolve_twice,
)


class Resolver:
    def __init__(self, answers) -> None:
        self.answers = answers
        self.calls = 0

    async def resolve(self, host: str) -> tuple[str, ...]:
        self.calls += 1
        answer = self.answers
        if callable(answer):
            return answer(host, self.calls)
        return answer


def test_parse_destination_variants() -> None:
    parsed = parse_destination("http://llm.corp.internal:8443/v1")
    assert parsed.scheme == "http"
    assert parsed.host == "llm.corp.internal"
    assert parsed.port == 8443
    assert parsed.path == "/v1"
    assert parse_destination("https://x.corp.internal").path == "/"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://x.corp.internal",
        "https://user:pass@x.corp.internal",
        "https:///nohost",
        "https://x.corp.internal:bad/",
        "https://bad host/",
    ],
)
def test_parse_destination_rejects_malformed(url: str) -> None:
    with pytest.raises(DestinationError):
        parse_destination(url)


def test_normalize_host_edges() -> None:
    assert normalize_host("LLM.Corp.Internal.") == "llm.corp.internal"
    with pytest.raises(DestinationError):
        normalize_host("")
    with pytest.raises(DestinationError):
        normalize_host("bad/host")


def test_ip_classification() -> None:
    assert is_ip_literal("10.0.0.1")
    assert not is_ip_literal("llm.corp.internal")
    assert is_metadata_ip("169.254.169.254")
    assert is_metadata_ip("fd00:ec2::254")
    assert not is_metadata_ip("not-an-ip")
    assert is_private_or_link_local("127.0.0.1")
    assert is_private_or_link_local("10.1.2.3")
    assert not is_private_or_link_local("93.184.216.34")
    assert not is_private_or_link_local("bad")


def test_pattern_matching() -> None:
    assert pattern_matches("llm.corp.internal", ".corp.internal")
    assert pattern_matches("llm.corp.internal", "*.corp.internal")
    assert pattern_matches("corp.internal", ".corp.internal")
    assert pattern_matches("llm.corp.internal", "llm.corp.internal")
    assert not pattern_matches("evilcorp.internal", ".corp.internal")
    assert not pattern_matches("llm.corp.internal", "")


def test_doh_dot_detection() -> None:
    assert is_doh_dot("dns.google", 443, "/resolve")
    assert is_doh_dot("llm.corp.internal", 853, "/")
    assert is_doh_dot("llm.corp.internal", 443, "/dns-query")
    assert not is_doh_dot("llm.corp.internal", 443, "/v1")


async def test_resolve_twice_requires_two_attempts() -> None:
    with pytest.raises(ValueError):
        await resolve_twice(Resolver(("10.0.0.1",)), "x", attempts=1)


async def test_resolve_twice_empty_or_error_denies() -> None:
    empty, reason = await resolve_twice(Resolver(()), "x")
    assert empty == ()
    assert reason == "dns_resolution_failed"

    def boom(_host: str, _call: int):
        raise OSError("dns down")

    _ips, reason = await resolve_twice(Resolver(boom), "x")
    assert reason == "dns_resolution_failed"


async def test_resolve_twice_stable_and_flip() -> None:
    stable, reason = await resolve_twice(Resolver(("10.0.0.2", "10.0.0.1")), "x")
    assert reason is None
    assert stable == ("10.0.0.1", "10.0.0.2")

    flip, reason = await resolve_twice(
        Resolver(lambda _host, call: ("10.0.0.1",) if call == 1 else ("10.0.0.9",)),
        "x",
    )
    assert reason == "toctou_mismatch"
    assert flip == ("10.0.0.9",)


async def test_system_resolver_failure_is_empty(monkeypatch) -> None:
    import services.egressgateway.fqdn as fqdn

    def fail(*_args, **_kwargs):
        raise OSError("no dns")

    monkeypatch.setattr(fqdn.socket, "getaddrinfo", fail)
    assert await SystemResolver().resolve("api.openai.com") == ()


def test_dlp_patterns_and_redaction() -> None:
    findings = scan_text(
        "AKIAABCDEFGHIJKLMNOP password=supersecret123 "
        "a@corp.internal 13800138000"
    )
    kinds = {finding.kind for finding in findings}
    assert {"aws_access_key", "generic_secret", "email", "phone"} <= kinds
    assert scan_bytes(None) == ()
    assert scan_bytes(b"hello") == ()
    assert "REDACTED" in redact("token=abcdefghijk")
    assert scan_text("sk-" + "a" * 24)[0].kind == "openai_key"