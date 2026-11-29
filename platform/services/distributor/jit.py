"""JIT token minter adapters: RFC 8693 exchange and GitLab project tokens."""

from __future__ import annotations

import base64
import hmac
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import jwt

from tidal.adapters.vault_crypto import RedisJitTokenRegistry
from tidal.errors import AuthError, ForbiddenError, UpstreamError, ValidationError

RFC8693_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
DEFAULT_JIT_NAME = "tidal-jit"
JWT_ALGORITHMS = ("HS256",)
SERVICE_ROLES = frozenset({"service", "platform-service", "platform-admin"})


def scope_to_string(scope: dict[str, Any]) -> str:
    scopes = scope.get("scopes")
    if isinstance(scopes, list):
        return " ".join(item for item in scopes if isinstance(item, str))
    single = scope.get("scope")
    return single if isinstance(single, str) else ""


def _secret_text(secret: Any) -> str:
    if not isinstance(secret, (bytes, bytearray)):
        raise ValidationError("credential secret must be bytes")
    try:
        return bytes(secret).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("credential secret is not valid UTF-8") from exc


class OAuth2TokenExchangeMinter:
    """RFC 8693 token exchange against the enterprise IdP (D-015)."""

    def __init__(
        self,
        *,
        token_endpoint: str,
        client_id: str,
        client_secret: str,
        revocation_endpoint: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        if not token_endpoint.startswith(("https://", "http://")):
            raise ValidationError("token_endpoint must be an http(s) URL")
        self._endpoint = token_endpoint
        self._client_id = client_id
        self._client_secret = client_secret
        self._revocation_endpoint = revocation_endpoint
        self._client = httpx.AsyncClient(transport=transport, timeout=timeout_s)

    def _auth(self) -> dict[str, str]:
        raw = f"{self._client_id}:{self._client_secret}".encode()
        return {"authorization": "Basic " + base64.b64encode(raw).decode("ascii")}

    async def exchange(
        self, *, host: str, scope: dict[str, Any], secret: Any, ttl_s: int
    ) -> str:
        data = {
            "grant_type": RFC8693_GRANT,
            "subject_token": _secret_text(secret),
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "requested_token_type": ACCESS_TOKEN_TYPE,
            "audience": host,
            "scope": scope_to_string(scope),
            "expires_in": str(ttl_s),
        }
        try:
            response = await self._client.post(
                self._endpoint, data=data, headers=self._auth()
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("token exchange failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"token exchange failed with status {response.status_code}"
            )
        try:
            token = response.json().get("access_token")
        except ValueError as exc:
            raise UpstreamError("token exchange returned invalid JSON") from exc
        if not isinstance(token, str) or not token:
            raise UpstreamError("token exchange returned no access token")
        return token

    async def revoke(self, token: str) -> None:
        if not self._revocation_endpoint:
            return
        data = {
            "token": token,
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        try:
            response = await self._client.post(self._revocation_endpoint, data=data)
        except httpx.HTTPError as exc:
            raise UpstreamError("token revocation failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"token revocation failed with status {response.status_code}"
            )


class GitLabProjectTokenMinter:
    """Creates a short-lived GitLab project access token (Q-010)."""

    def __init__(
        self,
        *,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        clock: Callable[[], datetime] | None = None,
        name_prefix: str = DEFAULT_JIT_NAME,
        revoke_token: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(transport=transport, timeout=timeout_s)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._name_prefix = name_prefix
        self._revoke_token = revoke_token
        self._tokens: dict[str, tuple[str, int]] = {}

    async def exchange(
        self, *, host: str, scope: dict[str, Any], secret: Any, ttl_s: int
    ) -> str:
        repo = scope.get("repo")
        if not isinstance(repo, str) or not repo:
            raise UpstreamError("gitlab token exchange requires a repo scope")
        scopes = scope.get("scopes")
        if not isinstance(scopes, list) or not all(
            isinstance(item, str) for item in scopes
        ):
            raise UpstreamError("gitlab token exchange requires a scopes list")
        expires_at = (self._clock() + timedelta(seconds=ttl_s)).date().isoformat()
        url = f"{self._base_url}/api/v4/projects/{quote(repo, safe='')}/access_tokens"
        body = {
            "name": f"{self._name_prefix}-{expires_at}",
            "scopes": scopes,
            "expires_at": expires_at,
        }
        try:
            response = await self._client.post(
                url, json=body, headers={"PRIVATE-TOKEN": _secret_text(secret)}
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("gitlab token exchange failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"gitlab token exchange failed with status {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpstreamError("gitlab token exchange returned invalid JSON") from exc
        token = payload.get("token")
        token_id = payload.get("id")
        if not isinstance(token, str) or not token or not isinstance(token_id, int):
            raise UpstreamError("gitlab token exchange returned no token")
        self._tokens[token] = (repo, token_id)
        return token

    async def revoke(self, token: str) -> None:
        entry = self._tokens.pop(token, None)
        if entry is None:
            return
        repo, token_id = entry
        url = (
            f"{self._base_url}/api/v4/projects/{quote(repo, safe='')}"
            f"/access_tokens/{token_id}"
        )
        headers = {"PRIVATE-TOKEN": self._revoke_token} if self._revoke_token else {}
        try:
            response = await self._client.delete(url, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError("gitlab token revocation failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"gitlab token revocation failed with status {response.status_code}"
            )


async def mint_jit_token_owner_bound(
    vault,
    cred_id: str,
    *,
    task_id: str,
    owner_uid: str,
    scope: dict[str, Any],
    ttl_s: int,
) -> str:
    """Mint a JIT token only for a credential owned by the declared caller.

    ``Vault.mint_jit_token`` is itself owner-less (it trusts the task window),
    so service-layer callers must go through this wrapper: knowing someone
    else's ``cred_id`` + task id is not enough to mint their credential.
    """

    if not isinstance(owner_uid, str) or not owner_uid:
        raise ForbiddenError("jit mint requires the caller owner_uid")
    credentials = await vault.list(owner_uid)
    if not any(credential.id == cred_id for credential in credentials):
        raise ForbiddenError("jit mint credential is not owned by the caller")
    return await vault.mint_jit_token(
        cred_id, task_id=task_id, scope=scope, ttl_s=ttl_s
    )


class TokenRevocationList(Protocol):
    async def is_revoked(self, jti: str) -> bool: ...


class RedisTokenRevocationList:
    """Shared JWT revocation denylist (downstream token validation)."""

    def __init__(self, redis: Any, *, prefix: str = "tidal:revoked:jwt") -> None:
        self._redis = redis
        self._prefix = prefix

    async def revoke(self, jti: str, *, ttl_s: int = 86_400) -> None:
        if not jti:
            raise ValidationError("jti is required to revoke a token")
        await self._redis.set(f"{self._prefix}:{jti}", "1", ex=max(1, ttl_s))

    async def is_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        return bool(await self._redis.exists(f"{self._prefix}:{jti}"))


@dataclass(frozen=True)
class DownstreamClaims:
    subject: str
    tenant_id: str
    role: str
    audience: str
    expires_at: datetime | None
    jti: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


class DownstreamTokenValidator:
    """Validate service JWTs (or the configured static token) for the distributor.

    The distributor is called by the API server, not by sandboxes.  It accepts
    a platform service JWT signed with the shared secret, checks audience,
    expiry and the shared revocation denylist, and requires a service role.
    The legacy static token remains supported for compatibility but is compared
    in constant time.
    """

    def __init__(
        self,
        *,
        static_token: str = "",
        jwt_secret: str = "",
        audience: str = "tidal-platform",
        issuer: str = "",
        revoked: TokenRevocationList | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._static_token = static_token
        self._secret = jwt_secret
        self._audience = audience
        self._issuer = issuer
        self._revoked = revoked
        self._clock = clock or (lambda: datetime.now(UTC))

    def _bearer(self, authorization: str) -> str:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthError("missing service token")
        token = authorization[len("bearer ") :].strip()
        if not token:
            raise AuthError("missing service token")
        return token

    def _static_claims(self) -> DownstreamClaims:
        return DownstreamClaims(
            subject="service:distributor-client",
            tenant_id="platform",
            role="service",
            audience=self._audience,
            expires_at=None,
            raw={"tidal:service": "static-token"},
        )

    async def validate(self, authorization: str) -> DownstreamClaims:
        token = self._bearer(authorization)
        if self._static_token and hmac.compare_digest(
            token.encode(), self._static_token.encode()
        ):
            return self._static_claims()
        if not self._secret:
            raise AuthError("invalid service token")
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=list(JWT_ALGORITHMS),
                audience=self._audience,
                issuer=self._issuer or None,
                options={"require": ["exp", "sub", "aud"], "verify_exp": False},
            )
        except jwt.InvalidTokenError as exc:
            raise AuthError("invalid service token") from exc
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            raise AuthError("service token has no expiry")
        now = self._clock()
        if now.timestamp() >= float(exp):
            raise AuthError("service token expired")
        role = str(payload.get("tidal:role") or "")
        is_service = role in SERVICE_ROLES or bool(payload.get("tidal:service"))
        if not is_service:
            raise ForbiddenError("platform service token required")
        jti = str(payload.get("jti") or "")
        if self._revoked is not None and jti and await self._revoked.is_revoked(jti):
            raise AuthError("service token revoked")
        tenant = str(payload.get("tidal:tenant") or "")
        return DownstreamClaims(
            subject=str(payload["sub"]),
            tenant_id=tenant,
            role=role or "service",
            audience=str(payload.get("aud") or self._audience),
            expires_at=datetime.fromtimestamp(float(exp), tz=UTC),
            jti=jti,
            raw=dict(payload),
        )


def build_shared_jit_registry(redis: Any) -> RedisJitTokenRegistry:
    """Shared JIT binding registry used by every distributor replica."""

    return RedisJitTokenRegistry(redis)


__all__ = [
    "DownstreamClaims",
    "DownstreamTokenValidator",
    "GitLabProjectTokenMinter",
    "OAuth2TokenExchangeMinter",
    "RedisTokenRevocationList",
    "TokenRevocationList",
    "build_shared_jit_registry",
    "mint_jit_token_owner_bound",
    "scope_to_string",
]