"""Internal notifier API (service-token protected)."""

from __future__ import annotations

import hmac
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError

from services.notifier.config import NotifierSettings
from services.notifier.errors import ServiceUnavailable
from services.notifier.service import NotifierService
from tidal.distribution import NotificationPreference
from tidal.errors import AuthError, ValidationError


class NotifyBody(BaseModel):
    uid: str = Field(min_length=1)
    event: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


class PreferenceBody(BaseModel):
    channels: list[Literal["im", "email", "inapp"]] = Field(
        default_factory=lambda: ["inapp"]
    )
    events: list[str] = Field(default_factory=list)
    im_webhook: str | None = None
    email: str | None = None


def ok(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": None}


def _authorise(request: Request, settings: NotifierSettings) -> None:
    expected = settings.service_token
    if not expected:
        raise ServiceUnavailable("notifier service token is not configured")
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise AuthError("missing service token")
    provided = header[len("bearer ") :].strip()
    if not provided or not hmac.compare_digest(
        provided.encode(), expected.encode()
    ):
        raise AuthError("invalid service token")


def build_router(service: NotifierService, settings: NotifierSettings) -> APIRouter:
    router = APIRouter()

    @router.post("/internal/v1/notify")
    async def notify(body: NotifyBody, request: Request) -> dict[str, Any]:
        _authorise(request, settings)
        delivered = await service.notify(body.uid, body.event, body.payload)
        return ok({"delivered": delivered})

    @router.get("/internal/v1/notification-preferences/{uid}")
    async def get_preference(uid: str, request: Request) -> dict[str, Any]:
        _authorise(request, settings)
        preference = await service.get_preference(uid)
        return ok(preference.model_dump(mode="json"))

    @router.put("/internal/v1/notification-preferences/{uid}")
    async def put_preference(
        uid: str, body: PreferenceBody, request: Request
    ) -> dict[str, Any]:
        _authorise(request, settings)
        try:
            preference = NotificationPreference(uid=uid, **body.model_dump())
        except PydanticValidationError as exc:
            raise ValidationError("invalid notification preference") from exc
        saved = await service.update_preference(preference)
        return ok(saved.model_dump(mode="json"))

    return router