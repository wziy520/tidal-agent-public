"""Iter4-A1 e2e: startup self-check + real proxy forwarding + durable audit."""

from __future__ import annotations

import asyncio
import socket

from services.egressgateway.audit import JsonlEgressAuditSink
from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.main import create_app
from services.egressgateway.policy import EgressPolicyEngine


class Resolver:
    def __init__(self, mapping: dict[str, tuple[str, ...]]) -> None:
        self.mapping = mapping

    async def resolve(self, host: str) -> tuple[str, ...]:
        return self.mapping.get(host, ())


class Upstream:
    def __init__(self) -> None:
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        self.connections = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:  # noqa: ANN001
        self.connections += 1
        data = await reader.read(64)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


async def test_egress_gateway_forwards_allowed_and_denies_external(tmp_path) -> None:
    upstream = Upstream()
    await upstream.start()
    audit_path = tmp_path / "egress-audit.jsonl"
    listen_port = _free_port()
    settings = EgressGatewaySettings(
        sovereignty_profile="airgap_b",
        egress_fqdn_allowlist=".corp.internal",
        egress_sni_allowlist=".corp.internal",
        egress_allowed_methods="GET,POST,CONNECT",
        egress_allowed_ports=f"443,{upstream.port}",
        egress_allowed_path_prefixes="/",
        egress_startup_check=True,
        egress_proxy_enabled=True,
        egress_proxy_listen=f"127.0.0.1:{listen_port}",
        egress_audit_path=str(audit_path),
    )
    resolver = Resolver(
        {"llm.corp.internal": ("127.0.0.1",), "api.openai.com": ()}
    )
    engine = EgressPolicyEngine(
        settings, resolver=resolver, audit_sink=JsonlEgressAuditSink(audit_path)
    )
    app = create_app(settings=settings, engine=engine, startup_resolver=resolver)
    try:
        async with app.router.lifespan_context(app):
            assert app.state.startup_report.passed is True
            assert app.state.proxy_server is not None

            reader, writer = await asyncio.open_connection("127.0.0.1", listen_port)
            target = f"llm.corp.internal:{upstream.port}"
            writer.write(
                f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
                "X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: tenant-1\r\n\r\n".encode()
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            assert b"200 Connection Established" in head
            writer.write(b"hello")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(64), timeout=5) == b"echo:hello"
            writer.close()
            await writer.wait_closed()

            reader, writer = await asyncio.open_connection("127.0.0.1", listen_port)
            writer.write(
                b"CONNECT api.openai.com:443 HTTP/1.1\r\nHost: api.openai.com:443\r\n"
                b"X-Tidal-Uid: u-1\r\nX-Tidal-Tenant-Id: tenant-1\r\n\r\n"
            )
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            assert b"403" in head
            writer.close()
            await writer.wait_closed()
            assert upstream.connections == 1
    finally:
        await upstream.stop()

    sink = JsonlEgressAuditSink(audit_path)
    assert sink.verify() is True
    lines = audit_path.read_text().strip().splitlines()
    assert len(lines) == 2
    assert '"allow"' in lines[0]
    assert '"deny"' in lines[1]