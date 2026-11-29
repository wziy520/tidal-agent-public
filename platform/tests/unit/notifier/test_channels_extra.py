"""Extra channel coverage: transport errors, SMTP adapter, email validation."""

from __future__ import annotations

import smtplib

import httpx
import pytest

from services.notifier.channels import EmailChannel, ImWebhookChannel, SmtpEmailSender
from tidal.distribution import NotificationPreference
from tidal.errors import UpstreamError, ValidationError


async def public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.asyncio
async def test_im_webhook_transport_error_and_aclose():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    channel = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        resolver=public_resolver,
        transport=httpx.MockTransport(handler),
    )
    preference = NotificationPreference(
        uid="u-1", channels=["im"], im_webhook="https://hooks.example.com/x"
    )
    with pytest.raises(UpstreamError):
        await channel.send("u-1", "e", {}, preference)
    await channel.aclose()


@pytest.mark.asyncio
async def test_email_channel_requires_destination():
    class Sender:
        async def send(self, to, subject, body):  # noqa: ANN001, ANN201, ARG002
            raise AssertionError("must not send")

    with pytest.raises(ValidationError):
        await EmailChannel(Sender()).send(
            "u-1", "e", {}, NotificationPreference(uid="u-1", channels=["inapp"])
        )


@pytest.mark.asyncio
async def test_smtp_sender_builds_and_sends_message(monkeypatch):
    sent: list[dict] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):  # noqa: ANN001
            sent.append({"host": host, "port": port, "timeout": timeout})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            sent[-1]["starttls"] = True

        def login(self, username, password):
            sent[-1]["login"] = (username, password)

        def send_message(self, message):
            sent[-1]["message"] = message

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    sender = SmtpEmailSender(
        "smtp.example.com",
        587,
        sender="tidal@example.com",
        username="user",
        password="pass",
        starttls=True,
    )
    await sender.send("to@example.com", "subject", "body")
    entry = sent[0]
    assert entry["host"] == "smtp.example.com" and entry["port"] == 587
    assert entry["starttls"] is True
    assert entry["login"] == ("user", "pass")
    message = entry["message"]
    assert message["To"] == "to@example.com"
    assert message["Subject"] == "subject"
    assert "body" in message.get_content()


@pytest.mark.asyncio
async def test_smtp_sender_without_tls_or_login(monkeypatch):
    sent: list[dict] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):  # noqa: ANN001
            sent.append({"host": host})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_message(self, message):
            sent[-1]["message"] = message

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    sender = SmtpEmailSender(
        "smtp.example.com", 25, sender="tidal@example.com", starttls=False
    )
    await sender.send("to@example.com", "subject", "body")
    assert "starttls" not in sent[0]
    assert "login" not in sent[0]