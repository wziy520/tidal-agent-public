"""Regression tests for the 2026-11-23 gateway logic audit (egress-gateway)."""

from __future__ import annotations

import asyncio
import json
import time

import jwt
import pytest
from httpx import ASGITransport, AsyncClient

from services.egressgateway.audit import EgressAuditEvent, JsonlEgressAuditSink
from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.main import create_app
from services.egressgateway.policy import EgressPolicyEngine, EgressRequest

from .test_proxy import IDENTITY, Harness, Upstream, _read_head

SECRET = "egress-shared-secret-0123456789abcdef"
AUDIENCE = "egress-gateway"


def _jwt(**overrides) -> str:
    now = int(time.time())
    claims = {
        "sub": "u-1",
        "tidal:tenant": "tenant-1",
        "tidal:task": "task-1",
        "aud": AUDIENCE,
        "exp": now + 120,
    }
    claims.update(overrides)
    return jwt.encode(claims, SECRET, algorithm="HS256")


class Resolver:
    def __init__(self, mapping):
        self.mapping = mapping

    async def resolve(self, host: str):
        return self.mapping.get(host, ())


class Sink:
    def __init__(self) -> None:
        self.events = []

    async def append(self, event) -> None:
        self.events.append(event)


@pytest.fixture
async def upstream():
    server = Upstream()
    await server.start()
    yield server
    await server.stop()


def _settings(**overrides) -> EgressGatewaySettings:
    values = {
        "sovereignty_profile": "airgap_b",
        "egress_fqdn_allowlist": ".corp.internal,.svc.cluster.local",
        "egress_sni_allowlist": ".corp.internal,.svc.cluster.local",
        "egress_allowed_methods": "GET,POST",
        "egress_allowed_ports": "443",
        "egress_allowed_path_prefixes": "/v1,/search",
    }
    values.update(overrides)
    return EgressGatewaySettings(**values)


def _engine(host: str, ip: str = "10.20.41.10", **overrides):
    sink = Sink()
    engine = EgressPolicyEngine(
        _settings(**overrides),
        resolver=Resolver({host: (ip,)}),
        audit_sink=sink,
    )
    return engine, sink


# --- P1-10: signed identity replaces spoofable headers ---------------------


@pytest.mark.asyncio
async def test_forged_identity_headers_are_rejected_when_token_mode_is_on(
    upstream: Upstream,
) -> None:
    harness = Harness(upstream)
    _settings_, _engine_, server, port = await harness.start(
        egress_identity_secret=SECRET,
        egress_identity_audience=AUDIENCE,
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"{harness.host}:{upstream.port}"
        writer.write(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{IDENTITY}\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"407" in head
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_valid_task_jwt_is_accepted_and_forwarded(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings_, _engine_, server, port = await harness.start(
        egress_identity_secret=SECRET,
        egress_identity_audience=AUDIENCE,
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"{harness.host}:{upstream.port}"
        writer.write(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
            f"Proxy-Authorization: Bearer {_jwt()}\r\n\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"200 Connection Established" in head
        writer.write(b"hello")
        await writer.drain()
        echoed = await asyncio.wait_for(reader.read(64), timeout=5)
        assert echoed.startswith(b"pong:")
        writer.close()
        await writer.wait_closed()
        assert harness.sink.events[-1].uid == "u-1"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_require_identity_token_without_secret_fails_fast(upstream: Upstream) -> None:
    harness = Harness(upstream)
    settings = harness.settings(egress_require_identity_token=True)
    from services.egressgateway.proxy import EgressProxy

    with pytest.raises(ValueError, match="egress_identity_secret"):
        EgressProxy(harness.engine(settings), settings)


@pytest.mark.asyncio
async def test_decision_api_requires_service_token_and_caps_body() -> None:
    settings = _settings(
        egress_service_token="service-token",
        egress_check_max_body_bytes=128,
    )
    engine, _sink = _engine("llm.corp.internal", **{
        "egress_service_token": "service-token",
        "egress_check_max_body_bytes": 128,
    })
    app = create_app(settings=settings, engine=engine)
    body = {
        "uid": "u-1",
        "tenant_id": "tenant-1",
        "method": "GET",
        "url": "https://llm.corp.internal/v1/models",
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://egress"
    ) as client:
        assert (
            await client.post("/internal/v1/egress/check", json=body)
        ).status_code == 401
        ok = await client.post(
            "/internal/v1/egress/check",
            json=body,
            headers={"Authorization": "Bearer service-token"},
        )
        assert ok.status_code == 200
        big = {**body, "padding": "x" * 500}
        too_large = await client.post(
            "/internal/v1/egress/check",
            json=big,
            headers={"Authorization": "Bearer service-token"},
        )
        assert too_large.status_code == 413


# --- P2-17: plain-HTTP query strings survive forwarding --------------------


@pytest.mark.asyncio
async def test_query_string_is_forwarded_upstream(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings_, _engine_, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/search?q=secret&page=2"
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"{IDENTITY}User-Agent: agent\r\n\r\n".encode()
        )
        await writer.drain()
        echoed = await asyncio.wait_for(reader.read(4096), timeout=5)
        # The echo upstream only records the first 64 request bytes, but the
        # query must never be dropped by the proxy in the first place.
        assert b"q=secret" in echoed
        assert b"/search" in echoed
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


# --- P3-3: response bytes are capped ---------------------------------------


@pytest.mark.asyncio
async def test_oversized_upstream_response_is_truncated(upstream: Upstream) -> None:
    upstream.response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 4096\r\nConnection: close\r\n\r\n"
        + b"x" * 4096
    )
    harness = Harness(upstream)
    _settings_, _engine_, server, port = await harness.start(
        egress_max_response_bytes=32
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/v1/models"
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"{IDENTITY}\r\n".encode()
        )
        await writer.drain()
        received = await asyncio.wait_for(reader.read(8192), timeout=5)
        assert len(received) <= 32
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


# --- P3-1: deployed endpoint suffixes drive internal classification --------


@pytest.mark.asyncio
async def test_custom_endpoint_suffix_is_treated_as_internal() -> None:
    engine, _sink = _engine(
        "llm.svc.cluster.local",
        egress_fqdn_allowlist=".svc.cluster.local",
        sovereignty_model_endpoint_suffixes=".svc.cluster.local",
    )
    decision = await engine.decide(
        EgressRequest(
            uid="u-1",
            tenant_id="tenant-1",
            method="GET",
            url="https://llm.svc.cluster.local/v1/models",
        )
    )
    assert decision.allowed is True
    assert ".svc.cluster.local" in engine.profile.endpoint_suffixes


# --- P3-4: startup verifies the whole audit chain -------------------------


@pytest.mark.asyncio
async def test_middle_audit_tampering_is_detected_at_startup(tmp_path) -> None:
    path = tmp_path / "egress.jsonl"
    sink = JsonlEgressAuditSink(path)
    for index in range(3):
        await sink.append(
            EgressAuditEvent(
                uid=f"u-{index}",
                tenant_id="tenant-1",
                method="GET",
                url="https://llm.corp.internal/v1/x",
                host="llm.corp.internal",
                port=443,
                decision="allow",
                reason="allowed",
            )
        )
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[1]["event"]["decision"] = "deny"  # middle line; tail stays valid
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    with pytest.raises(ValueError, match="chain"):
        JsonlEgressAuditSink(path)


# --- P3-5: path prefix matching honours segment boundaries -----------------


@pytest.mark.asyncio
async def test_path_prefix_does_not_match_a_longer_segment() -> None:
    engine, _sink = _engine("llm.corp.internal")
    allowed = await engine.decide(
        EgressRequest(
            uid="u-1",
            tenant_id="tenant-1",
            method="GET",
            url="https://llm.corp.internal/v1/models",
        )
    )
    blocked = await engine.decide(
        EgressRequest(
            uid="u-1",
            tenant_id="tenant-1",
            method="GET",
            url="https://llm.corp.internal/v1x/secret",
        )
    )
    assert allowed.allowed is True
    assert blocked.allowed is False
    assert blocked.reason == "path_not_allowed"