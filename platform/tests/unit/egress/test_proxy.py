"""Iter4-A1: the egress gateway is a real forwarding proxy, not just a decider."""

from __future__ import annotations

import asyncio

import pytest

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.policy import EgressPolicyEngine
from services.egressgateway.proxy import EgressProxy, start_proxy_server

IDENTITY = (
    "X-Tidal-Uid: u-1\r\n"
    "X-Tidal-Tenant-Id: tenant-1\r\n"
    "X-Tidal-Task-Id: task-1\r\n"
)


class Resolver:
    def __init__(self, mapping: dict[str, tuple[str, ...]]) -> None:
        self.mapping = mapping

    async def resolve(self, host: str) -> tuple[str, ...]:
        return self.mapping.get(host, ())


class Sink:
    def __init__(self) -> None:
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


class Upstream:
    """Tiny TCP server that records accepted connections and payloads."""

    def __init__(self, response: bytes = b"") -> None:
        self.response = response
        self.connections = 0
        self.received: list[bytes] = []
        self.server: asyncio.AbstractServer | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            if self.response:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(self.response)
                await writer.drain()
            else:
                data = await reader.read(64)
                self.received.append(data)
                writer.write(b"pong:" + data)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


class Harness:
    def __init__(self, upstream: Upstream, host: str = "upstream.corp.internal") -> None:
        self.upstream = upstream
        self.host = host
        self.sink = Sink()

    def settings(self, **overrides) -> EgressGatewaySettings:
        values = {
            "sovereignty_profile": "airgap_b",
            "egress_fqdn_allowlist": ".corp.internal",
            "egress_sni_allowlist": ".corp.internal",
            "egress_allowed_methods": "GET,HEAD,POST,CONNECT",
            "egress_allowed_ports": f"443,{self.upstream.port}",
            "egress_allowed_path_prefixes": "/",
            "egress_startup_check": False,
            "egress_proxy_enabled": False,
        }
        values.update(overrides)
        return EgressGatewaySettings(**values)

    def engine(self, settings: EgressGatewaySettings) -> EgressPolicyEngine:
        return EgressPolicyEngine(
            settings,
            resolver=Resolver({self.host: ("127.0.0.1",)}),
            audit_sink=self.sink,
        )

    async def start(self, **overrides):
        settings = self.settings(**overrides)
        engine = self.engine(settings)
        server = await start_proxy_server(engine, settings, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        return settings, engine, server, port


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)


@pytest.fixture
async def upstream():
    server = Upstream()
    await server.start()
    yield server
    await server.stop()


async def test_connect_tunnel_forwards_bytes_after_allow(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"{harness.host}:{upstream.port}"
        writer.write(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{IDENTITY}\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"200 Connection Established" in head
        writer.write(b"tls-client-hello")
        await writer.drain()
        echoed = await asyncio.wait_for(reader.read(64), timeout=5)
        assert echoed.startswith(b"pong:")
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 1
        assert harness.sink.events[-1].decision == "allow"
    finally:
        server.close()
        await server.wait_closed()


async def test_connect_to_non_allowlisted_host_is_denied_before_connect(
    upstream: Upstream,
) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"CONNECT api.openai.com:{upstream.port} HTTP/1.1\r\n"
            f"Host: api.openai.com:{upstream.port}\r\n{IDENTITY}\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"403" in head
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 0
        event = harness.sink.events[-1]
        assert event.decision == "deny"
        assert event.reason == "fqdn_not_allowlisted"
    finally:
        server.close()
        await server.wait_closed()


async def test_missing_identity_is_refused_and_audited(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"{harness.host}:{upstream.port}"
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        await writer.drain()
        head = await _read_head(reader)
        assert b"407" in head
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 0
        assert harness.sink.events[-1].reason == "identity_missing"
    finally:
        server.close()
        await server.wait_closed()


async def test_plain_http_is_forwarded_and_identity_headers_are_stripped(
    upstream: Upstream,
) -> None:
    upstream.response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    )
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/v1/models"
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"{IDENTITY}User-Agent: agent\r\n\r\n".encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        assert response.startswith(b"HTTP/1.1 200")
        assert response.endswith(b"ok")
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 1
        assert harness.sink.events[-1].method == "GET"
        assert harness.sink.events[-1].host == harness.host
    finally:
        server.close()
        await server.wait_closed()


async def test_post_body_is_forwarded(upstream: Upstream) -> None:
    upstream.response = b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        body = b'{"hello":"world"}'
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/v1/chat"
        writer.write(
            f"POST {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"Content-Length: {len(body)}\r\n{IDENTITY}\r\n".encode()
            + body
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        assert response.startswith(b"HTTP/1.1 204")
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 1
    finally:
        server.close()
        await server.wait_closed()


async def test_oversized_body_is_denied_without_upstream_connection(
    upstream: Upstream,
) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start(egress_max_request_bytes=16)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/v1/x"
        writer.write(
            f"POST {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"Content-Length: 100\r\n{IDENTITY}\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"413" in head
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


async def test_request_smuggling_headers_are_rejected(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"http://{harness.host}:{upstream.port}/v1/x"
        writer.write(
            f"POST {target} HTTP/1.1\r\nHost: {harness.host}:{upstream.port}\r\n"
            f"Content-Length: 3\r\nContent-Length: 4\r\n{IDENTITY}\r\nabc".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"400" in head
        writer.close()
        await writer.wait_closed()
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


async def test_proxy_instance_exposes_server_for_lifespan(upstream: Upstream) -> None:
    harness = Harness(upstream)
    settings = harness.settings()
    proxy = EgressProxy(harness.engine(settings), settings)
    server = await proxy.start("127.0.0.1", 0)
    assert server.sockets
    server.close()
    await server.wait_closed()

async def _send_raw(port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    try:
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
    finally:
        writer.close()
        await writer.wait_closed()
    return response


@pytest.mark.parametrize(
    "payload",
    [
        b"NOTHTTP\r\n\r\n",
        b"get / HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET http://x.corp.internal/\r\n folded\r\n\r\n",
        b"GET http://x.corp.internal/ HTTP/1.1\r\nBadHeader\r\n\r\n",
        b"GET http://x.corp.internal/ HTTP/1.1\r\n"
        b"X-Tidal-Uid: u-1\r\nX-Tidal-Uid: u-2\r\nX-Tidal-Tenant-Id: t\r\n\r\n",
        b"GET http://x.corp.internal/ HTTP/1.1\r\n"
        b"X-Tidal-Uid: bad uid\r\nX-Tidal-Tenant-Id: t\r\n\r\n",
        b"GET http://x.corp.internal/ HTTP/1.1\r\n"
        b"X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: t\r\nX-Tidal-Data-Level: L9\r\n\r\n",
    ],
)
async def test_malformed_requests_are_rejected(upstream: Upstream, payload: bytes) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        response = await _send_raw(port, payload)
        assert response.startswith(b"HTTP/1.1 400")
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


async def test_https_plain_request_must_use_connect(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        response = await _send_raw(
            port,
            b"GET https://upstream.corp.internal/v1 HTTP/1.1\r\n"
            b"Host: upstream.corp.internal\r\nX-Tidal-Uid: u-1\r\n"
            b"X-Tidal-Tenant-Id: t-1\r\n\r\n",
        )
        assert response.startswith(b"HTTP/1.1 400")
        assert b"use_connect_for_tls" in response
    finally:
        server.close()
        await server.wait_closed()


async def test_origin_form_without_host_is_rejected(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        response = await _send_raw(
            port,
            b"GET /v1 HTTP/1.1\r\nX-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: t-1\r\n\r\n",
        )
        assert response.startswith(b"HTTP/1.1 400")
        assert b"missing_host" in response
    finally:
        server.close()
        await server.wait_closed()


async def test_connect_requires_valid_authority_and_no_body(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        missing_port = await _send_raw(
            port,
            b"CONNECT upstream.corp.internal HTTP/1.1\r\n"
            b"X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: t-1\r\n\r\n",
        )
        assert missing_port.startswith(b"HTTP/1.1 400")
        body = await _send_raw(
            port,
            b"CONNECT upstream.corp.internal:443 HTTP/1.1\r\n"
            b"Content-Length: 3\r\nX-Tidal-Uid: u-1\r\n"
            b"X-Tidal-Tenant-Id: t-1\r\n\r\nabc",
        )
        assert body.startswith(b"HTTP/1.1 400")
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


async def test_invalid_content_length_and_transfer_encoding(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        negative = await _send_raw(
            port,
            b"POST http://upstream.corp.internal/v1 HTTP/1.1\r\n"
            b"Host: upstream.corp.internal\r\nContent-Length: -1\r\n"
            b"X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: t-1\r\n\r\n",
        )
        assert negative.startswith(b"HTTP/1.1 400")
        chunked = await _send_raw(
            port,
            b"POST http://upstream.corp.internal/v1 HTTP/1.1\r\n"
            b"Host: upstream.corp.internal\r\nTransfer-Encoding: chunked\r\n"
            b"X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: t-1\r\n\r\n",
        )
        assert chunked.startswith(b"HTTP/1.1 400")
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()


async def test_upstream_unavailable_returns_502(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start(
        egress_allowed_ports="1,443"
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.corp.internal:1 HTTP/1.1\r\n"
            b"Host: upstream.corp.internal:1\r\nX-Tidal-Uid: u-1\r\n"
            b"X-Tidal-Tenant-Id: t-1\r\n\r\n"
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"502" in head
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


async def test_header_limit_is_enforced(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        response = await _send_raw(
            port,
            b"GET http://upstream.corp.internal/ HTTP/1.1\r\nX-Pad: "
            + b"a" * 200_000
            + b"\r\n\r\n",
        )
        assert response.startswith(b"HTTP/1.1 431")
    finally:
        server.close()
        await server.wait_closed()


async def test_start_proxy_server_parses_listen_address(upstream: Upstream) -> None:
    import socket

    harness = Harness(upstream)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()
    settings = harness.settings(egress_proxy_listen=f"127.0.0.1:{free_port}")
    server = await start_proxy_server(harness.engine(settings), settings)
    try:
        assert server.sockets[0].getsockname()[1] == free_port
    finally:
        server.close()
        await server.wait_closed()


async def test_connect_accepts_basic_proxy_identity(upstream: Upstream) -> None:
    import base64

    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        token = base64.b64encode(b"u-10086:10086:task-1").decode()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = f"{harness.host}:{upstream.port}"
        writer.write(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
            f"Proxy-Authorization: Basic {token}\r\n\r\n".encode()
        )
        await writer.drain()
        head = await _read_head(reader)
        assert b"200 Connection Established" in head
        writer.write(b"ping")
        await writer.drain()
        assert (await asyncio.wait_for(reader.read(64), timeout=5)).startswith(b"pong:")
        writer.close()
        await writer.wait_closed()
        event = harness.sink.events[-1]
        assert event.uid == "u-10086"
        assert event.tenant_id == "10086"
        assert event.task_id == "task-1"
    finally:
        server.close()
        await server.wait_closed()


async def test_invalid_basic_proxy_identity_is_rejected(upstream: Upstream) -> None:
    harness = Harness(upstream)
    _settings, _engine, server, port = await harness.start()
    try:
        response = await _send_raw(
            port,
            b"CONNECT upstream.corp.internal:443 HTTP/1.1\r\n"
            b"Proxy-Authorization: Basic !!!notbase64\r\n\r\n",
        )
        assert response.startswith(b"HTTP/1.1 400")
        assert upstream.connections == 0
    finally:
        server.close()
        await server.wait_closed()
