"""Notifier settings (``TIDAL_NOTIFIER_*``)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class NotifierSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_NOTIFIER_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    service_token: str = Field(default="", repr=False)
    # Durable state (preferences / in-app / dead letters); mount a volume.
    state_dir: str = "/var/lib/tidal/notifier"
    max_attempts: int = Field(default=3, ge=1, le=3)
    retry_backoff_ms: int = Field(default=200, ge=0)
    im_webhook_allowlist: list[str] = Field(default_factory=list)
    allow_http: bool = False
    im_timeout_s: float = Field(default=10.0, gt=0.0)
    email_from: str = "tidal@localhost"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, gt=0)
    smtp_starttls: bool = True
    smtp_username: str = ""
    smtp_password: str = Field(default="", repr=False)