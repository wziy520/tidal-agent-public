"""Credential registration schemas; responses are metadata-only (D-017)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tidal.distribution import Credential, CredentialPurpose


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CredentialRegisterRequest(_Strict):
    purpose: CredentialPurpose
    host: str = Field(min_length=1, max_length=255)
    scope: dict[str, Any] = Field(default_factory=dict)
    secret: str = Field(min_length=1, max_length=65_536, repr=False)
    ttl_s: int | None = Field(default=None, gt=0)


class CredentialRead(_Strict):
    id: str
    owner_uid: str
    purpose: CredentialPurpose
    host: str
    scope: dict[str, Any]
    status: str
    expires_at: datetime | None = None
    created_at: datetime
    last_used_at: datetime | None = None


def credential_to_read(credential: Credential) -> CredentialRead:
    metadata = credential.metadata_only()
    return CredentialRead(
        id=metadata.id,
        owner_uid=metadata.owner_uid,
        purpose=metadata.purpose,
        host=metadata.host,
        scope=dict(metadata.scope),
        status=metadata.status,
        expires_at=metadata.expires_at,
        created_at=metadata.created_at,
        last_used_at=metadata.last_used_at,
    )