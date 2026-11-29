"""Credential API orchestration: owner binding and metadata-only responses."""

from __future__ import annotations

from services.apiserver.auth.jwt import Principal
from services.apiserver.schemas.credentials import CredentialRegisterRequest
from services.apiserver.settings import APISettings
from tidal.distribution import Credential
from tidal.errors import UpstreamError, ValidationError
from tidal.ports import CredentialVault


class CredentialService:
    def __init__(
        self, vault: CredentialVault | None, settings: APISettings
    ) -> None:
        self._vault = vault
        self._settings = settings

    def _require_vault(self) -> CredentialVault:
        if self._vault is None:
            raise UpstreamError("credential vault is not configured")
        return self._vault

    async def register(
        self, *, principal: Principal, payload: CredentialRegisterRequest
    ) -> Credential:
        vault = self._require_vault()
        secret = payload.secret.encode("utf-8")
        if len(secret) > self._settings.credential_max_secret_bytes:
            raise ValidationError("credential secret is too large")
        ttl_s = payload.ttl_s or self._settings.credential_default_ttl_s
        if ttl_s > self._settings.credential_max_ttl_s:
            raise ValidationError("credential ttl exceeds the platform maximum")
        credential = await vault.register(
            principal.uid,
            payload.purpose,
            payload.host,
            dict(payload.scope),
            secret,
            ttl_s,
        )
        return credential.metadata_only()

    async def list(self, *, principal: Principal) -> list[Credential]:
        vault = self._require_vault()
        return await vault.list(principal.uid)

    async def revoke(self, *, principal: Principal, cred_id: str) -> None:
        vault = self._require_vault()
        await vault.revoke(cred_id, principal.uid)