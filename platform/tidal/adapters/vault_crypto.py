"""Envelope-encryption primitives, host policy and stores for the vault."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tidal.distribution import (
    Credential,
    CredentialPurpose,
    normalize_host,
    relative_path_segments,
    validate_branch,
    validate_repo,
)
from tidal.errors import ValidationError
from tidal.models import AuditEntry
from tidal.ports import AuditRepo

logger = logging.getLogger(__name__)

DEFAULT_CREDENTIAL_TTL_S = 30 * 24 * 3600
MAX_CREDENTIAL_TTL_S = 90 * 24 * 3600
MAX_SECRET_BYTES = 64 * 1024
MAX_JIT_TTL_S = 3600
_SECRET = bytes | bytearray
_REQUIRED_SCOPE: dict[CredentialPurpose, tuple[str, ...]] = {
    CredentialPurpose.GIT_PUSH: ("repo", "branch"),
    CredentialPurpose.GIT_CLONE: ("repo",),
    CredentialPurpose.FILE_SYNC: ("path_prefix",),
}


def zero_buffer(buffer: bytearray | None) -> None:
    if buffer is not None and len(buffer):
        buffer[:] = b"\x00" * len(buffer)


def as_buffer(secret: _SECRET, field: str = "secret") -> bytearray:
    if not isinstance(secret, (bytes, bytearray)):
        raise ValidationError(f"{field} must be bytes")
    return bytearray(secret)


def credential_aad(cred_id: str, owner_uid: str, purpose: Any, host: str) -> bytes:
    value = getattr(purpose, "value", purpose)
    return f"{cred_id}|{owner_uid}|{value}|{host}".encode()


_SECRET_SCOPE_KEY = re.compile(
    r"(?i)(^|_)(password|secret|api_?key|access_key|private_key|credential)($|_)"
    r"|^token$|_token$|^token_"
)
#: Keys accepted in a credential scope.  Scope is stored in cleartext, so it
#: must never be a place to smuggle secrets or routing overrides.
_ALLOWED_SCOPE_KEYS = frozenset(
    {
        "repo",
        "repos",
        "branch",
        "path_prefix",
        "scopes",
        "host",
        "server",
        "server_name",
        "tool",
        "tools",
        "connector_id",
        "permissions",
        "read_only",
    }
)


def scope_is_subset(requested: Any, granted: Any) -> bool:
    if isinstance(requested, dict):
        if not isinstance(granted, dict):
            return False
        return all(
            key in granted and scope_is_subset(value, granted[key])
            for key, value in requested.items()
        )
    if isinstance(requested, (list, tuple)):
        if not isinstance(granted, (list, tuple)):
            return False
        return all(
            any(
                type(item) is type(candidate) and item == candidate
                for candidate in granted
            )
            for item in requested
        )
    # Strict scalar comparison: ``True == 1`` and ``1 == 1.0`` must not grant.
    if isinstance(requested, bool) or isinstance(granted, bool):
        return isinstance(requested, bool) and requested is granted
    return type(requested) is type(granted) and requested == granted


def validate_scope(purpose: CredentialPurpose, scope: dict[str, Any]) -> None:
    if not isinstance(scope, dict):
        raise ValidationError("credential scope must be an object")
    for key in scope:
        if not isinstance(key, str) or _SECRET_SCOPE_KEY.search(key):
            raise ValidationError(
                "credential scope must not contain secret-shaped keys"
            )
        if key not in _ALLOWED_SCOPE_KEYS:
            raise ValidationError(f"unknown credential scope key: {key!r}")
    for key in _REQUIRED_SCOPE.get(purpose, ()):
        if not isinstance(scope.get(key), str) or not scope[key]:
            raise ValidationError(f"credential scope requires {key!r}")
    if purpose is CredentialPurpose.GIT_PUSH:
        validate_repo(scope["repo"])
        validate_branch(scope["branch"], allow_pattern=True)
    elif purpose is CredentialPurpose.GIT_CLONE:
        validate_repo(scope["repo"])
    elif purpose is CredentialPurpose.FILE_SYNC:
        relative_path_segments(scope["path_prefix"])
    if "scopes" in scope and (
        not isinstance(scope["scopes"], list)
        or not all(isinstance(item, str) for item in scope["scopes"])
    ):
        raise ValidationError("scope.scopes must be a list of strings")
    if "repos" in scope:
        repos = scope["repos"]
        if not isinstance(repos, (list, tuple)) or not repos:
            raise ValidationError("scope.repos must be a non-empty list")
        for pattern in repos:
            if not isinstance(pattern, str) or not pattern:
                raise ValidationError("scope.repos entries must be strings")
            if "*" in pattern:
                raise ValidationError(
                    "scope.repos patterns must not use wildcards; list repos explicitly"
                )
            validate_repo(pattern)


class HostPolicy:
    """Unified repository + department self-built host registry (Q-010)."""

    def __init__(
        self,
        entries: tuple[str, ...] | list[str] = (),
        *,
        per_owner: Mapping[str, tuple[str, ...] | list[str]] | None = None,
        require: bool = True,
    ) -> None:
        # Fail closed by default: an empty/missing registry denies every host.
        # Development stacks must opt in explicitly with ``require=False``.
        self._entries = tuple(_normalise_entry(entry) for entry in entries)
        self._per_owner = {
            owner: tuple(_normalise_entry(entry) for entry in entries)
            for owner, entries in (per_owner or {}).items()
        }
        self._require = require

    def is_allowed(self, owner_uid: str, host: str) -> bool:
        if _host_matches(host, self._entries):
            return True
        if _host_matches(host, self._per_owner.get(owner_uid, ())):
            return True
        return not self._require


def _normalise_entry(entry: str) -> str:
    if entry.startswith("."):
        return "." + normalize_host(entry[1:])
    return normalize_host(entry.strip("."))


def _host_matches(host: str, entries: tuple[str, ...]) -> bool:
    for entry in entries:
        if entry.startswith("."):
            if host.endswith(entry) and len(host) > len(entry):
                return True
        elif host == entry:
            return True
    return False


class CredentialStore(Protocol):
    async def get(self, cred_id: str) -> Credential | None: ...
    async def save(self, credential: Credential) -> None: ...
    async def list_by_owner(self, owner_uid: str) -> list[Credential]: ...


class MemoryCredentialStore:
    """Development store; production replaces this with encrypted PG/Vault."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._items: dict[str, Credential] = {}

    async def get(self, cred_id: str) -> Credential | None:
        async with self._lock:
            return self._items.get(cred_id)

    async def save(self, credential: Credential) -> None:
        async with self._lock:
            self._items[credential.id] = credential

    async def list_by_owner(self, owner_uid: str) -> list[Credential]:
        async with self._lock:
            items = [c for c in self._items.values() if c.owner_uid == owner_uid]
        items.sort(key=lambda c: (-c.created_at.timestamp(), c.id))
        return items


class KMS(Protocol):
    async def generate_data_key(self, *, aad: bytes) -> tuple[bytearray, bytes]: ...
    async def unwrap_data_key(self, wrapped: bytes, *, aad: bytes) -> bytearray: ...


class LocalKMS:
    """Development KMS: a 32-byte master key held in process memory."""

    def __init__(self, master_key: bytes) -> None:
        if not isinstance(master_key, (bytes, bytearray)) or len(master_key) != 32:
            raise ValidationError("KMS master key must be 32 bytes")
        self._cipher = AESGCM(bytes(master_key))

    @classmethod
    def from_ref(cls, ref: str) -> LocalKMS:
        try:
            key = base64.b64decode(ref, validate=True)
        except Exception as exc:  # noqa: BLE001 - configuration failure
            raise ValidationError("KMS master key ref is not valid base64") from exc
        return cls(key)

    def _seal(self, dek: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(12)
        return b"\x01" + nonce + self._cipher.encrypt(nonce, dek, aad)

    async def generate_data_key(self, *, aad: bytes) -> tuple[bytearray, bytes]:
        dek = bytearray(os.urandom(32))
        return dek, self._seal(bytes(dek), aad)

    async def unwrap_data_key(self, wrapped: bytes, *, aad: bytes) -> bytearray:
        if not isinstance(wrapped, bytes) or len(wrapped) < 30 or wrapped[:1] != b"\x01":
            raise ValidationError("wrapped data key has an invalid format")
        return bytearray(self._cipher.decrypt(wrapped[1:13], wrapped[13:], aad))


async def envelope_encrypt(
    kms: KMS, plaintext: _SECRET, *, aad: bytes
) -> tuple[bytes, bytes]:
    buffer = as_buffer(plaintext, "plaintext")
    dek, wrapped = await kms.generate_data_key(aad=aad)
    try:
        nonce = os.urandom(12)
        ciphertext = AESGCM(bytes(dek)).encrypt(nonce, bytes(buffer), aad)
        return b"\x01" + nonce + ciphertext, wrapped
    finally:
        zero_buffer(buffer)
        zero_buffer(dek)


async def envelope_decrypt(
    kms: KMS, ciphertext: bytes, wrapped: bytes, *, aad: bytes
) -> bytearray:
    if not isinstance(ciphertext, bytes) or len(ciphertext) < 30 or ciphertext[:1] != b"\x01":
        raise ValidationError("credential ciphertext has an invalid format")
    dek = await kms.unwrap_data_key(wrapped, aad=aad)
    try:
        return bytearray(AESGCM(bytes(dek)).decrypt(ciphertext[1:13], ciphertext[13:], aad))
    finally:
        zero_buffer(dek)


@dataclass(frozen=True)
class TaskWindow:
    task_id: str
    owner_uid: str
    starts_at: datetime
    closes_at: datetime | None

    def contains(self, now: datetime) -> bool:
        if now < self.starts_at:
            return False
        return self.closes_at is None or now < self.closes_at


def window_from_task(task: Any, *, grace_s: int = 3600) -> TaskWindow:
    """Build the credential-use window from an immutable task snapshot."""

    start = task.started_at or task.created_at
    if task.finished_at is not None:
        end = task.finished_at + timedelta(seconds=grace_s)
    elif task.deadline is not None:
        end = task.deadline + timedelta(seconds=grace_s)
    else:
        end = None
    return TaskWindow(
        task_id=task.id, owner_uid=task.owner_uid, starts_at=start, closes_at=end
    )


def remaining_ttl(credential: Credential, window: TaskWindow, now: datetime) -> int | None:
    candidates: list[int] = []
    if window.closes_at is not None:
        candidates.append(int((window.closes_at - now).total_seconds()))
    if credential.expires_at is not None:
        candidates.append(int((credential.expires_at - now).total_seconds()))
    return min(candidates) if candidates else None


async def append_audit(
    repo: AuditRepo | None,
    action: str,
    actor: str,
    payload: dict[str, Any],
    *,
    now: datetime,
) -> None:
    if repo is None:
        return
    entry = AuditEntry(
        entry_id=uuid.uuid4().hex,
        actor=actor,
        action=action,
        target=str(payload.get("credential_id") or payload.get("task_id") or ""),
        payload=payload,
        ts=now,
    )
    await repo.append(entry)


class JitTokenMinter(Protocol):
    async def exchange(
        self, *, host: str, scope: dict[str, Any], secret: _SECRET, ttl_s: int
    ) -> str: ...

    async def revoke(self, token: str) -> None: ...


class VaultMetrics(Protocol):
    def record(self, event: str, outcome: str) -> None: ...


class NullVaultMetrics:
    def record(self, event: str, outcome: str) -> None:  # noqa: ARG002
        return None


def default_alert(kind: str, detail: Mapping[str, Any]) -> None:
    logger.warning("vault alert kind=%s detail=%s", kind, dict(detail))


@dataclass(frozen=True)
class MintedToken:
    token: str
    minter: JitTokenMinter
    expires_at: datetime


@dataclass(frozen=True)
class JitTokenRecord:
    """Persisted binding of one minted JIT token (audit P2-8).

    The token string is only revocable while its binding is discoverable by
    task/credential/owner; keeping it solely in process memory meant an
    apiserver restart made leaked tokens unrevocable for the rest of their TTL.
    """

    token: str
    task_id: str
    owner_uid: str
    credential_id: str
    expires_at: datetime
    record_id: str = ""


class JitTokenRegistry(Protocol):
    async def add(self, record: JitTokenRecord) -> None: ...

    async def by_task(self, task_id: str) -> list[JitTokenRecord]: ...

    async def by_credential(self, credential_id: str) -> list[JitTokenRecord]: ...

    async def owner_tasks(self, owner_uid: str) -> list[str]: ...

    async def remove(self, record: JitTokenRecord) -> None: ...


class MemoryJitTokenRegistry:
    """Development/default registry; production injects a Redis/PG-backed one."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[tuple[str, str], JitTokenRecord] = {}

    async def add(self, record: JitTokenRecord) -> None:
        async with self._lock:
            self._records[(record.task_id, record.record_id or record.token)] = record

    async def by_task(self, task_id: str) -> list[JitTokenRecord]:
        async with self._lock:
            return [
                record
                for (record_task, _), record in self._records.items()
                if record_task == task_id
            ]

    async def by_credential(self, credential_id: str) -> list[JitTokenRecord]:
        async with self._lock:
            return [
                record
                for record in self._records.values()
                if record.credential_id == credential_id
            ]

    async def owner_tasks(self, owner_uid: str) -> list[str]:
        async with self._lock:
            return sorted(
                {
                    record.task_id
                    for record in self._records.values()
                    if record.owner_uid == owner_uid
                }
            )

    async def remove(self, record: JitTokenRecord) -> None:
        async with self._lock:
            self._records.pop(
                (record.task_id, record.record_id or record.token), None
            )


class RedisJitTokenRegistry:
    """Redis-backed JIT token registry surviving process restarts (audit P2-8)."""

    def __init__(self, redis: Any, *, prefix: str = "tidal:jit") -> None:
        self._redis = redis
        self._prefix = prefix

    def _token_key(self, record: JitTokenRecord) -> str:
        material = f"{record.record_id}|{record.token}".encode()
        digest = hashlib.sha256(material).hexdigest()
        return f"{self._prefix}:token:{digest}"

    @staticmethod
    def _index(prefix: str, value: str) -> str:
        return f"{prefix}:{value}"

    async def add(self, record: JitTokenRecord) -> None:
        payload = json.dumps(
            {
                "token": record.token,
                "task_id": record.task_id,
                "owner_uid": record.owner_uid,
                "credential_id": record.credential_id,
                "expires_at": record.expires_at.isoformat(),
                "record_id": record.record_id,
            }
        )
        ttl = max(1, int((record.expires_at - datetime.now(UTC)).total_seconds()))
        token_key = self._token_key(record)
        pipe = self._redis.pipeline()
        pipe.set(token_key, payload, ex=ttl)
        pipe.sadd(self._index(f"{self._prefix}:task", record.task_id), token_key)
        pipe.sadd(
            self._index(f"{self._prefix}:cred", record.credential_id), token_key
        )
        pipe.sadd(self._index(f"{self._prefix}:owner", record.owner_uid), token_key)
        await pipe.execute()

    async def _load(self, keys: list[str]) -> list[JitTokenRecord]:
        if not keys:
            return []
        values = await self._redis.mget(keys)
        records: list[JitTokenRecord] = []
        for value in values:
            if not value:
                continue
            data = json.loads(value)
            records.append(
                JitTokenRecord(
                    token=data["token"],
                    task_id=data["task_id"],
                    owner_uid=data["owner_uid"],
                    credential_id=data["credential_id"],
                    expires_at=datetime.fromisoformat(data["expires_at"]),
                    record_id=data.get("record_id", ""),
                )
            )
        return records

    async def by_task(self, task_id: str) -> list[JitTokenRecord]:
        keys = list(
            await self._redis.smembers(self._index(f"{self._prefix}:task", task_id))
        )
        return await self._load(keys)

    async def by_credential(self, credential_id: str) -> list[JitTokenRecord]:
        keys = list(
            await self._redis.smembers(
                self._index(f"{self._prefix}:cred", credential_id)
            )
        )
        return await self._load(keys)

    async def owner_tasks(self, owner_uid: str) -> list[str]:
        keys = list(
            await self._redis.smembers(self._index(f"{self._prefix}:owner", owner_uid))
        )
        return sorted({record.task_id for record in await self._load(keys)})

    async def remove(self, record: JitTokenRecord) -> None:
        token_key = self._token_key(record)
        pipe = self._redis.pipeline()
        pipe.delete(token_key)
        pipe.srem(self._index(f"{self._prefix}:task", record.task_id), token_key)
        pipe.srem(
            self._index(f"{self._prefix}:cred", record.credential_id), token_key
        )
        pipe.srem(self._index(f"{self._prefix}:owner", record.owner_uid), token_key)
        await pipe.execute()


__all__ = [
    "DEFAULT_CREDENTIAL_TTL_S",
    "MAX_CREDENTIAL_TTL_S",
    "MAX_JIT_TTL_S",
    "MAX_SECRET_BYTES",
    "CredentialStore",
    "HostPolicy",
    "JitTokenMinter",
    "JitTokenRecord",
    "JitTokenRegistry",
    "KMS",
    "LocalKMS",
    "MemoryCredentialStore",
    "MemoryJitTokenRegistry",
    "MintedToken",
    "NullVaultMetrics",
    "RedisJitTokenRegistry",
    "TaskWindow",
    "VaultMetrics",
    "append_audit",
    "as_buffer",
    "credential_aad",
    "default_alert",
    "envelope_decrypt",
    "envelope_encrypt",
    "remaining_ttl",
    "scope_is_subset",
    "validate_scope",
    "window_from_task",
    "zero_buffer",
]