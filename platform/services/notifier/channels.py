"""Notification channels: in-app, IM webhook (SSRF guarded) and email."""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from services.mcpgateway.ssrf import Resolver, SsrfValidator
from services.notifier.models import InAppNotification
from tidal.distribution import NotificationPreference
from tidal.errors import UpstreamError, ValidationError

logger = logging.getLogger(__name__)


class Channel(Protocol):
    name: str

    async def send(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: NotificationPreference,
    ) -> None: ...


class InAppStore(Protocol):
    async def append(self, notification: InAppNotification) -> None: ...
    async def list(self, uid: str | None = None) -> list[InAppNotification]: ...


class MemoryInAppStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._items: list[InAppNotification] = []

    async def append(self, notification: InAppNotification) -> None:
        async with self._lock:
            self._items.append(notification)

    async def list(self, uid: str | None = None) -> list[InAppNotification]:
        async with self._lock:
            return [item for item in self._items if uid is None or item.uid == uid]


class InAppChannel:
    name = "inapp"

    def __init__(
        self, store: InAppStore, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._store = store
        self._clock = clock or (lambda: datetime.now(UTC))

    async def send(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: NotificationPreference,  # noqa: ARG002
    ) -> None:
        await self._store.append(
            InAppNotification(
                id=uuid.uuid4().hex,
                uid=uid,
                event=event,
                payload=dict(payload),
                created_at=self._clock(),
            )
        )


class ImWebhookChannel:
    name = "im"

    def __init__(
        self,
        *,
        host_allowlist: tuple[str, ...] = (),
        allow_http: bool = False,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._validator = SsrfValidator(
            host_allowlist=tuple(host_allowlist),
            require_allowlist=True,
            allow_http=allow_http,
            resolver=resolver,
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=timeout_s,
            # Do not let HTTP(S)_PROXY or redirects re-resolve the URL past
            # the SSRF allowlist check performed above.
            trust_env=False,
            follow_redirects=False,
        )

    async def send(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: NotificationPreference,
    ) -> None:
        url = preference.im_webhook or ""
        await self._validator.validate(url)
        body = json.dumps(
            {"event": event, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        try:
            response = await self._client.post(
                url, content=body, headers={"content-type": "application/json"}
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("im webhook delivery failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"im webhook delivery failed with status {response.status_code}"
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class EmailSender(Protocol):
    async def send(self, to: str, subject: str, body: str) -> None: ...


class EmailChannel:
    name = "email"

    def __init__(self, sender: EmailSender) -> None:
        self._sender = sender

    async def send(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        preference: NotificationPreference,
    ) -> None:
        if not preference.email:
            raise ValidationError("email channel has no destination")
        body = json.dumps(payload, sort_keys=True, default=str)
        await self._sender.send(preference.email, f"[TidalAgent] {event}", body)


class SmtpEmailSender:
    """Minimal SMTP sender; production wiring supplies host/credentials."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        sender: str,
        username: str = "",
        password: str = "",
        starttls: bool = True,
    ) -> None:
        self._host = host
        self._port = port
        self._sender = sender
        self._username = username
        self._password = password
        self._starttls = starttls

    def _send_sync(self, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self._sender
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        with smtplib.SMTP(self._host, self._port, timeout=10) as client:
            if self._starttls:
                client.starttls()
            if self._username:
                client.login(self._username, self._password)
            client.send_message(message)

    async def send(self, to: str, subject: str, body: str) -> None:  # pragma: no cover
        await asyncio.to_thread(self._send_sync, to, subject, body)