"""Authentication request/response schemas.

The console contract is canonical here: ``/auth/dev-login``,
``/auth/refresh`` and ``/auth/me`` all use the same snake_case session user,
and login returns both an access token and a rotating refresh token.  The
legacy ``/auth/dev-token`` route keeps its historical ``token`` shape.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

Role = Literal["employee", "tenant-admin", "platform-admin", "auditor"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DevTokenRequest(_Strict):
    # ``uid`` is canonical (contract §9); ``username`` remains a validation
    # alias so older console builds keep working during the migration.
    uid: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("uid", "username"),
    )
    tenant_id: str | None = Field(default=None, max_length=64)
    role: Role = "employee"


class TokenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class RefreshRequest(_Strict):
    refresh_token: str = Field(min_length=1, max_length=512)


class LogoutRequest(_Strict):
    refresh_token: str | None = Field(default=None, max_length=512)


class SessionUserResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str
    tenant_id: str
    role: Role
    display_name: str
    scopes: list[str] = Field(default_factory=list)


class LoginResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    user: SessionUserResponse


class MeResponse(SessionUserResponse):
    """Alias kept for imports; ``/auth/me`` returns the session user."""


class LogoutResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    logged_out: bool = True