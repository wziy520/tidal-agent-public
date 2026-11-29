"""Notifier process assembly (port 8007)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import uvicorn

from services.notifier.app import create_app
from services.notifier.channels import (
    EmailChannel,
    ImWebhookChannel,
    InAppChannel,
    SmtpEmailSender,
)
from services.notifier.config import NotifierSettings
from services.notifier.dispatcher import NotificationDispatcher
from services.notifier.durable import (
    FileDeadLetterQueue,
    FileInAppStore,
    FilePreferenceStore,
)
from services.notifier.metrics import NotifierMetrics
from services.notifier.service import NotifierService

logger = logging.getLogger(__name__)

SERVICE_PORT = 8007


def build_service(  # pragma: no cover - wiring
    settings: NotifierSettings, metrics: NotifierMetrics
) -> NotifierService:
    state_dir = Path(settings.state_dir)
    preferences = FilePreferenceStore(state_dir / "preferences.json")
    in_app = InAppChannel(FileInAppStore(state_dir / "in_app.json"))
    im = ImWebhookChannel(
        host_allowlist=tuple(settings.im_webhook_allowlist),
        allow_http=settings.allow_http,
        timeout_s=settings.im_timeout_s,
    )
    email = EmailChannel(
        SmtpEmailSender(
            settings.smtp_host or "localhost",
            settings.smtp_port,
            sender=settings.email_from,
            username=settings.smtp_username,
            password=settings.smtp_password,
            starttls=settings.smtp_starttls,
        )
    )
    dispatcher = NotificationDispatcher(
        preferences,
        {"inapp": in_app, "im": im, "email": email},
        FileDeadLetterQueue(state_dir / "dead_letters.json"),
        max_attempts=settings.max_attempts,
        retry_backoff_s=settings.retry_backoff_ms / 1000.0,
        metrics=metrics,
    )
    return NotifierService(dispatcher, preferences)


async def main() -> None:  # pragma: no cover - process entrypoint
    logging.basicConfig(level=logging.INFO)
    settings = NotifierSettings()
    metrics = NotifierMetrics()
    service = build_service(settings, metrics)
    app = create_app(service, settings, metrics)
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=SERVICE_PORT, log_level="info")
    )
    await server.serve()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())