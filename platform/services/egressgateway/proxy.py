"""Real forwarding egress proxy (CONNECT tunnel + plain HTTP) with policy.

The decision API in ``routes.py`` answers "may this request leave?" - this
module is the data plane that makes the gateway the *only* exit path:

* ``CONNECT host:port`` establishes an opaque TCP/TLS tunnel to the resolved,
  allowlisted backend.  TLS stays end-to-end (the proxy never terminates it).
* Plain ``http://`` requests are parsed, size-limited, DLP-scanned, forwarded
  to the resolved IP, and the response is streamed back.
* Identity normally comes from a signed platform task JWT presented as
  ``Proxy-Authorization: Bearer <jwt>`` (``egress_identity_secret``).  For
  development only, ``X-Tidal-Uid`` / ``X-Tidal-Tenant-Id`` headers injected
  by the runner are trusted when no secret is configured; requests without
  identity are refused with ``407`` and audited.
* Limitation (P3-2): the proxy does not terminate TLS, so ``sni_patterns``
  only constrain the CONNECT host name; the real inner SNI cannot be checked
  on an opaque tunnel.  Enforce it at the L7 layer if that guarantee is needed.
* Every allow/deny is written through :class:`EgressPolicyEngine`, whose audit
  sink fails closed.

The proxy connects to the **resolved IP** returned by the policy engine, not a
second DNS lookup, closing the FQDN-policy TOCTOU window.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import re
from dataclasses import dataclass
from urllib.parse import unquote

import jwt

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.fqdn import DestinationError, normalize_host, parse_destination
from services.egressgateway.policy import EgressDecision, EgressPolicyEngine, EgressRequest

logger = logging.getLogger(__name__)

__all__ = ["EgressProxy", "ProxyRequestError", "RequestHead", "start_proxy_server"]

HEAD_LIMIT = 64 * 1024
HEAD_TIMEOUT_S = 15.0
CONNECT_TIMEOUT_S = 10.0
CHUNK = 64 * 1024
IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
METHOD_RE = re.compile(r"^[A-Z]{3,10}$")
DATA_LEVELS = frozenset({"L1", "L2", "L3", "L4"})
HOP_BY_HOP = frozenset(
    {
        "connection",
        "proxy-connection",
        "keep-alive",
        "proxy-authorization",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "host",
    }
)
IDENTITY_HEADERS = frozenset(
    {"x-tidal-uid", "x-tidal-tenant-id", "x-tidal-task-id", "x-tidal-data-level"}
)


class ProxyRequestError(Exception):
    """A request the proxy refuses before/without reaching policy."""

    def __init__(self, status: int, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class RequestHead:
    method: str
    target: str
    version: str
    headers: tuple[tuple[str, str], ...]

    def get(self, name: str) -> str | None:
        values = self.get_all(name)
        return values[0] if values else None

    def get_all(self, name: str) -> tuple[str, ...]:
        lowered = name.lower()
        return tuple(value for key, value in self.headers if key == lowered)


@dataclass(frozen=True)
class Identity:
    uid: str
    tenant_id: str
    task_id: str | None
    data_level: str


def _parse_head(raw: bytes) -> RequestHead:
    text = raw.decode("latin-1")
    lines = text.split("\r\n")
    while lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise ProxyRequestError(400, "empty_request")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise ProxyRequestError(400, "malformed_request_line")
    method, target, version = parts
    if not METHOD_RE.match(method):
        raise ProxyRequestError(400, "invalid_method")
    if not target or not version.startswith("HTTP/1."):
        raise ProxyRequestError(400, "invalid_request")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if line[:1] in (" ", "\t"):
            raise ProxyRequestError(400, "obsolete_line_folding")
        name, separator, value = line.partition(":")
        if not separator or not name or " " in name:
            raise ProxyRequestError(400, "malformed_header")
        headers.append((name.strip().lower(), value.strip()))
    return RequestHead(method, target, version, tuple(headers))


async def _read_head(reader: asyncio.StreamReader) -> RequestHead | None:
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=HEAD_TIMEOUT_S)
    except TimeoutError as exc:
        raise ProxyRequestError(408, "header_timeout") from exc
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError as exc:
        raise ProxyRequestError(431, "headers_too_large") from exc
    if len(raw) > HEAD_LIMIT:
        raise ProxyRequestError(431, "headers_too_large")
    return _parse_head(raw)


def _basic_identity(head: RequestHead) -> tuple[str, str, str | None] | None:
    value = head.get("proxy-authorization")
    if not value:
        return None
    scheme, _, encoded = value.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ProxyRequestError(400, "invalid_identity") from exc
    parts = decoded.split(":")
    if len(parts) < 2 or not all(parts[:2]):
        raise ProxyRequestError(400, "invalid_identity")
    task_id = unquote(parts[2]) if len(parts) > 2 and parts[2] else None
    return unquote(parts[0]), unquote(parts[1]), task_id


def _bearer_token(head: RequestHead) -> str | None:
    for name in ("proxy-authorization", "authorization"):
        value = head.get(name)
        if not value:
            continue
        scheme, _, token = value.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()
    return None


def _token_identity(head: RequestHead, settings: EgressGatewaySettings) -> Identity:
    """Verify a platform task JWT; spoofable headers are never consulted."""

    token = _bearer_token(head)
    if token is None:
        raise ProxyRequestError(407, "identity_missing")
    try:
        claims = jwt.decode(
            token,
            settings.egress_identity_secret,
            algorithms=["HS256"],
            audience=settings.egress_identity_audience,
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise ProxyRequestError(407, "invalid_identity_token") from exc
    uid = claims.get("sub")
    tenant_id = claims.get("tidal:tenant")
    task_id = claims.get("tidal:task")
    if not isinstance(uid, str) or not uid or not isinstance(tenant_id, str) or not tenant_id:
        raise ProxyRequestError(407, "invalid_identity_token")
    if task_id is not None and not isinstance(task_id, str):
        raise ProxyRequestError(407, "invalid_identity_token")
    if not IDENTITY_RE.match(uid) or not IDENTITY_RE.match(tenant_id):
        raise ProxyRequestError(400, "invalid_identity")
    if task_id is not None and not IDENTITY_RE.match(task_id):
        raise ProxyRequestError(400, "invalid_identity")
    data_level = str(claims.get("tidal:data_level") or "L2").upper()
    if data_level not in DATA_LEVELS:
        raise ProxyRequestError(400, "invalid_data_level")
    return Identity(uid, tenant_id, task_id, data_level)


def _identity(head: RequestHead, settings: EgressGatewaySettings) -> Identity:
    if settings.egress_identity_secret:
        return _token_identity(head, settings)
    if settings.egress_require_identity_token:
        raise ProxyRequestError(407, "identity_token_required")
    for name in IDENTITY_HEADERS:
        if len(head.get_all(name)) > 1:
            raise ProxyRequestError(400, "duplicate_identity_header")
    uid = head.get("x-tidal-uid")
    tenant_id = head.get("x-tidal-tenant-id")
    task_id = head.get("x-tidal-task-id")
    if not uid or not tenant_id:
        # Proxy clients (agent Jobs, control-plane services) cannot set custom
        # headers on a CONNECT, so Basic proxy auth carries uid:tenant:task.
        basic = _basic_identity(head)
        if basic is not None:
            uid, tenant_id, basic_task = basic
            task_id = task_id or basic_task
    if not uid or not tenant_id:
        raise ProxyRequestError(407, "identity_missing")
    if not IDENTITY_RE.match(uid) or not IDENTITY_RE.match(tenant_id):
        raise ProxyRequestError(400, "invalid_identity")
    if task_id is not None and not IDENTITY_RE.match(task_id):
        raise ProxyRequestError(400, "invalid_identity")
    data_level = (head.get("x-tidal-data-level") or "L2").upper()
    if data_level not in DATA_LEVELS:
        raise ProxyRequestError(400, "invalid_data_level")
    return Identity(uid, tenant_id, task_id, data_level)


def _content_length(head: RequestHead) -> int:
    values = head.get_all("content-length")
    if len(values) > 1:
        raise ProxyRequestError(400, "duplicate_content_length")
    if head.get_all("transfer-encoding"):
        raise ProxyRequestError(400, "chunked_request_not_supported")
    if not values:
        return 0
    try:
        length = int(values[0])
    except ValueError as exc:
        raise ProxyRequestError(400, "invalid_content_length") from exc
    if length < 0:
        raise ProxyRequestError(400, "invalid_content_length")
    return length


def _split_authority(target: str) -> tuple[str, int]:
    authority = target
    host: str
    port: int
    try:
        if authority.startswith("["):
            host, _, rest = authority[1:].partition("]")
            port_text = rest.removeprefix(":")
            port = int(port_text)
        else:
            host, _, port_text = authority.rpartition(":")
            if not host or not port_text:
                raise ValueError
            port = int(port_text)
    except (TypeError, ValueError) as exc:
        raise ProxyRequestError(400, "invalid_connect_target") from exc
    if not 1 <= port <= 65535:
        raise ProxyRequestError(400, "invalid_connect_target")
    try:
        return normalize_host(host), port
    except DestinationError as exc:
        raise ProxyRequestError(400, "invalid_connect_target") from exc


class EgressProxy:
    """Policy-enforcing forward proxy over asyncio streams."""

    def __init__(
        self,
        engine: EgressPolicyEngine,
        settings: EgressGatewaySettings | None = None,
    ) -> None:
        self.engine = engine
        self.settings = settings or engine.settings
        self._idle_timeout = self.settings.egress_tunnel_idle_timeout_s
        if self.settings.egress_require_identity_token and not (
            self.settings.egress_identity_secret
        ):
            raise ValueError(
                "egress_require_identity_token=true requires egress_identity_secret"
            )
        if not self.settings.egress_identity_secret:
            logger.warning(
                "egress proxy trusts X-Tidal-* identity headers; configure "
                "egress_identity_secret in production"
            )

    # -- server --------------------------------------------------------
    async def start(self, host: str = "0.0.0.0", port: int = 8443) -> asyncio.AbstractServer:
        return await asyncio.start_server(
            self.handle, host, port, limit=HEAD_LIMIT * 2
        )

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await _read_head(reader)
            if head is None:
                return
            identity = _identity(head, self.settings)
            if head.method == "CONNECT":
                await self._handle_connect(head, identity, reader, writer)
            else:
                await self._handle_http(head, identity, reader, writer)
        except ProxyRequestError as exc:
            if exc.reason in {
                "identity_missing",
                "identity_token_required",
                "invalid_identity",
                "invalid_identity_token",
                "invalid_data_level",
            }:
                await self._audit_identity_failure(writer)
            await self._respond(writer, exc.status, exc.reason)
        except (TimeoutError, ConnectionError, OSError):
            logger.info("egress proxy client connection ended abnormally")
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    # -- policy --------------------------------------------------------
    async def _audit_identity_failure(self, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            await self.engine.deny(
                uid="anonymous",
                tenant_id="unknown",
                method="CONNECT",
                url="https://unknown.invalid/",
                reason="identity_missing",
            )
        _ = writer

    async def _decide(
        self,
        identity: Identity,
        *,
        method: str,
        url: str,
        sni: str | None = None,
        body: bytes | None = None,
    ) -> EgressDecision:
        return await self.engine.decide(
            EgressRequest(
                uid=identity.uid,
                tenant_id=identity.tenant_id,
                task_id=identity.task_id,
                method=method,
                url=url,
                sni=sni,
                body=body,
                data_level=identity.data_level,
            )
        )

    # -- CONNECT -------------------------------------------------------
    async def _handle_connect(
        self,
        head: RequestHead,
        identity: Identity,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        host, port = _split_authority(head.target)
        if _content_length(head):
            raise ProxyRequestError(400, "connect_body_not_allowed")
        decision = await self._decide(
            identity,
            method="CONNECT",
            url=f"https://{host}:{port}/",
            sni=host,
        )
        if not decision.allowed:
            await self._respond(client_writer, 403, decision.reason)
            return
        if not decision.resolved_ips:
            await self._respond(client_writer, 502, "dns_resolution_failed")
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(decision.resolved_ips[0], port),
                timeout=CONNECT_TIMEOUT_S,
            )
        except (TimeoutError, OSError):
            await self._respond(client_writer, 502, "upstream_unavailable")
            return
        client_writer.write(
            b"HTTP/1.1 200 Connection Established\r\n"
            b"Proxy-Agent: tidal-egress-gateway\r\n\r\n"
        )
        await client_writer.drain()
        try:
            await asyncio.gather(
                self._pipe(client_reader, upstream_writer),
                self._pipe(upstream_reader, client_writer),
            )
        finally:
            with contextlib.suppress(Exception):
                upstream_writer.close()
                await upstream_writer.wait_closed()

    # -- plain HTTP ----------------------------------------------------
    async def _handle_http(
        self,
        head: RequestHead,
        identity: Identity,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        url = self._absolute_url(head)
        try:
            parsed = parse_destination(url)
        except DestinationError as exc:
            raise ProxyRequestError(400, "invalid_destination") from exc
        if parsed.scheme != "http":
            raise ProxyRequestError(400, "use_connect_for_tls")
        length = _content_length(head)
        max_bytes = self.settings.egress_max_request_bytes
        if length > max_bytes:
            await self.engine.deny(
                uid=identity.uid,
                tenant_id=identity.tenant_id,
                method=head.method,
                url=url,
                reason="request_too_large",
                task_id=identity.task_id,
                data_level=identity.data_level,
            )
            await self._respond(client_writer, 413, "request_too_large")
            return
        body = b""
        if length:
            body = await asyncio.wait_for(client_reader.readexactly(length), timeout=HEAD_TIMEOUT_S)
        decision = await self._decide(
            identity, method=head.method, url=url, body=body
        )
        if not decision.allowed:
            await self._respond(client_writer, 403, decision.reason)
            return
        if not decision.resolved_ips:
            await self._respond(client_writer, 502, "dns_resolution_failed")
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(decision.resolved_ips[0], parsed.port),
                timeout=CONNECT_TIMEOUT_S,
            )
        except (TimeoutError, OSError):
            await self._respond(client_writer, 502, "upstream_unavailable")
            return
        try:
            upstream_writer.write(
                self._upstream_request(
                    head, parsed.host, parsed.request_target, body
                )
            )
            await upstream_writer.drain()
            total = 0
            while True:
                chunk = await asyncio.wait_for(
                    upstream_reader.read(CHUNK), timeout=self._idle_timeout
                )
                if not chunk:
                    break
                total += len(chunk)
                if total > self.settings.egress_max_response_bytes:
                    logger.warning(
                        "egress upstream response exceeded the configured limit"
                    )
                    break
                client_writer.write(chunk)
                await client_writer.drain()
        except (TimeoutError, ConnectionError, OSError):
            logger.info("egress proxy upstream ended abnormally")
        finally:
            with contextlib.suppress(Exception):
                upstream_writer.close()
                await upstream_writer.wait_closed()

    def _absolute_url(self, head: RequestHead) -> str:
        target = head.target
        try:
            parse_destination(target)
        except DestinationError:
            if "://" in target:
                raise ProxyRequestError(400, "invalid_destination") from None
        else:
            return target
        host_header = head.get("host")
        if not host_header:
            raise ProxyRequestError(400, "missing_host")
        return f"http://{host_header}{target}"

    def _upstream_request(
        self, head: RequestHead, host: str, path: str, body: bytes
    ) -> bytes:
        connection_tokens = {
            token.strip().lower()
            for value in head.get_all("connection")
            for token in value.split(",")
            if token.strip()
        }
        forwarded: list[tuple[str, str]] = []
        for name, value in head.headers:
            if name in HOP_BY_HOP or name in IDENTITY_HEADERS or name.startswith("proxy-"):
                continue
            if name in connection_tokens:
                continue
            if any(char in value for char in ("\r", "\n", "\x00")):
                raise ProxyRequestError(400, "invalid_header_value")
            forwarded.append((name, value))
        lines = [f"{head.method} {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
        lines.extend(f"{name}: {value}" for name, value in forwarded)
        if body:
            lines.append(f"Content-Length: {len(body)}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body

    # -- relay ---------------------------------------------------------
    async def _pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                data = await asyncio.wait_for(reader.read(CHUNK), timeout=self._idle_timeout)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (TimeoutError, ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.write_eof()

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, reason: str
    ) -> None:
        body = f"{reason}\n".encode()
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n".encode()
            + body
        )
        with contextlib.suppress(Exception):
            await writer.drain()


async def start_proxy_server(
    engine: EgressPolicyEngine,
    settings: EgressGatewaySettings,
    *,
    host: str | None = None,
    port: int | None = None,
) -> asyncio.AbstractServer:
    """Start the forwarding listener (callers own shutdown)."""

    from services.egressgateway.selfcheck import parse_listen

    if host is None or port is None:
        parsed_host, parsed_port = parse_listen(settings.egress_proxy_listen)
        host = host if host is not None else parsed_host
        port = port if port is not None else parsed_port
    return await EgressProxy(engine, settings).start(host, port)