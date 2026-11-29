"""KMS-backed signing for audit anchors (envelope-encrypted DEKs).

The audit Merkle root must be signed with a key that is separated from the
audit administrator.  A plain HMAC secret is not enough: the key has to live
behind a KMS, be versioned, and support rotation without invalidating older
anchors.  This module provides three pieces:

* :class:`LocalEnvelopeKMS` - a real envelope implementation.  A 32-byte
  master key (from ``TIDAL_KMS_MASTER_KEY_B64`` or a state file) wraps one
  32-byte data-encryption key (DEK) per key version with AES-GCM.  Signatures
  are HMAC-SHA256 over the payload with the unwrapped DEK and embed the key
  version, so rotation and old-signature verification work offline.
* :class:`VaultTransitKMS` - the production path.  Keys are created as
  Ed25519 in Vault's transit engine; ``sign``/``verify``/``rotate`` map to the
  transit API and every network failure is fail-closed.
* :func:`build_anchor_signer` - environment-driven factory used by the
  enterprise composition root (``services/wiring/enterprise.py``).

The module uses synchronous calls because the audit anchor service signs and
verifies in memory; the Vault client is a short-lived request against an
internal endpoint.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tidal.errors import TidalError, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_KEY_REF = "kms://tidal/audit-merkle"
DEFAULT_VAULT_MOUNT = "transit"
DEFAULT_VAULT_KEY_NAME = "tidal-audit-merkle"
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
_STATE_SCHEMA = 1
_WRAP_VERSION = b"\x01"
_SIGNATURE_RE = re.compile(r"^local:v(\d+):([0-9a-f]{64})$")

__all__ = [
    "DEFAULT_KEY_REF",
    "DEFAULT_VAULT_KEY_NAME",
    "DEFAULT_VAULT_MOUNT",
    "KmsAnchorSigner",
    "KmsConfigError",
    "KmsError",
    "KmsIntegrityError",
    "KmsSettings",
    "KmsUnavailableError",
    "LocalEnvelopeKMS",
    "SigningKMS",
    "VaultTransitKMS",
    "build_anchor_signer",
    "build_signing_kms",
    "kms_settings_from_env",
]


class KmsError(TidalError):
    """Base class for KMS failures (fail-closed)."""

    code = "kms_error"
    http_status = 500


class KmsConfigError(KmsError, ValidationError):
    """The KMS is not configured safely or the configuration is invalid."""

    code = "kms_config_error"


class KmsIntegrityError(KmsError):
    """Wrapped key material or signatures failed authentication."""

    code = "kms_integrity_error"


class KmsUnavailableError(KmsError):
    """The external KMS cannot be reached; callers must deny."""

    code = "kms_unavailable"


class SigningKMS(Protocol):
    """Versioned signing interface used by the audit anchor signer."""

    key_ref: str

    def sign(self, key_ref: str, payload: bytes) -> str: ...

    def verify(self, key_ref: str, payload: bytes, signature: str) -> bool: ...

    def rotate(self, key_ref: str) -> int: ...

    def active_version(self, key_ref: str) -> int: ...


def _require_bytes(payload: bytes) -> bytes:
    if not isinstance(payload, (bytes, bytearray)):
        raise ValidationError("KMS payload must be bytes")
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValidationError("KMS payload exceeds the maximum size")
    return bytes(payload)


def _require_key_ref(key_ref: str) -> str:
    if not isinstance(key_ref, str) or not key_ref.strip():
        raise ValidationError("KMS key_ref must not be empty")
    if len(key_ref) > 512:
        raise ValidationError("KMS key_ref is too long")
    return key_ref.strip()


def _wrap_aad(key_ref: str, version: int) -> bytes:
    return f"tidal-kms|{key_ref}|v{version}".encode()


def _zero(buffer: bytearray | None) -> None:
    if buffer is not None and len(buffer):
        buffer[:] = b"\x00" * len(buffer)


class LocalEnvelopeKMS:
    """Local AES-GCM envelope KMS with versioned DEKs and rotation."""

    def __init__(
        self,
        master_key: bytes,
        *,
        state_path: str | Path | None = None,
        key_ref: str | None = None,
    ) -> None:
        if not isinstance(master_key, (bytes, bytearray)) or len(master_key) != 32:
            raise KmsConfigError("KMS master key must be 32 bytes")
        self._master = AESGCM(bytes(master_key))
        self._state_path = Path(state_path).expanduser() if state_path else None
        self._state: dict[str, dict[int, bytes]] = {}
        self._lock = threading.Lock()
        if key_ref is not None:
            self.key_ref = _require_key_ref(key_ref)
        self._load_state()

    # -- state ---------------------------------------------------------
    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            document = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KmsIntegrityError("KMS state file is unreadable or corrupt") from exc
        if not isinstance(document, dict) or document.get("schema") != _STATE_SCHEMA:
            raise KmsIntegrityError("KMS state file has an unsupported schema")
        keys = document.get("keys")
        if not isinstance(keys, dict):
            raise KmsIntegrityError("KMS state file is missing key material")
        loaded: dict[str, dict[int, bytes]] = {}
        try:
            for key_ref, entry in keys.items():
                versions = entry["versions"]
                loaded[key_ref] = {
                    int(version): base64.b64decode(wrapped, validate=True)
                    for version, wrapped in versions.items()
                }
                if not loaded[key_ref]:
                    raise ValueError("empty versions")
        except (KeyError, TypeError, ValueError) as exc:
            raise KmsIntegrityError("KMS state file has invalid key material") from exc
        self._state = loaded

    def _persist(self) -> None:
        if self._state_path is None:
            return
        document = {
            "schema": _STATE_SCHEMA,
            "keys": {
                key_ref: {
                    "versions": {
                        str(version): base64.b64encode(wrapped).decode("ascii")
                        for version, wrapped in sorted(versions.items())
                    }
                }
                for key_ref, versions in self._state.items()
            },
        }
        payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_name(f".{self._state_path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._state_path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    # -- envelope ------------------------------------------------------
    def _wrap(self, dek: bytes, key_ref: str, version: int) -> bytes:
        nonce = os.urandom(12)
        return _WRAP_VERSION + nonce + self._master.encrypt(
            nonce, dek, _wrap_aad(key_ref, version)
        )

    def _unwrap(self, wrapped: bytes, key_ref: str, version: int) -> bytearray:
        if not isinstance(wrapped, bytes) or len(wrapped) < 30 or wrapped[:1] != _WRAP_VERSION:
            raise KmsIntegrityError("wrapped data key has an invalid format")
        try:
            plaintext = self._master.decrypt(
                wrapped[1:13], wrapped[13:], _wrap_aad(key_ref, version)
            )
        except InvalidTag as exc:
            raise KmsIntegrityError("wrapped data key failed authentication") from exc
        if len(plaintext) != 32:
            raise KmsIntegrityError("unwrapped data key has an invalid length")
        return bytearray(plaintext)

    def _ensure_key(self, key_ref: str) -> dict[int, bytes]:
        versions = self._state.get(key_ref)
        if versions is None:
            versions = {1: self._wrap(os.urandom(32), key_ref, 1)}
            self._state[key_ref] = versions
            self._persist()
        return versions

    # -- protocol ------------------------------------------------------
    def sign(self, key_ref: str, payload: bytes) -> str:
        key_ref = _require_key_ref(key_ref)
        data = _require_bytes(payload)
        with self._lock:
            versions = self._ensure_key(key_ref)
            version = max(versions)
            wrapped = versions[version]
        dek = self._unwrap(wrapped, key_ref, version)
        try:
            digest = hmac.new(bytes(dek), data, hashlib.sha256).hexdigest()
        finally:
            _zero(dek)
        return f"local:v{version}:{digest}"

    def verify(self, key_ref: str, payload: bytes, signature: str) -> bool:
        if not isinstance(signature, str):
            return False
        match = _SIGNATURE_RE.match(signature)
        if match is None:
            return False
        try:
            key_ref = _require_key_ref(key_ref)
            data = _require_bytes(payload)
        except ValidationError:
            return False
        version = int(match.group(1))
        with self._lock:
            versions = self._state.get(key_ref, {})
            wrapped = versions.get(version)
        if wrapped is None:
            return False
        try:
            dek = self._unwrap(wrapped, key_ref, version)
        except KmsIntegrityError:
            return False
        try:
            expected = hmac.new(bytes(dek), data, hashlib.sha256).hexdigest()
        finally:
            _zero(dek)
        return hmac.compare_digest(expected, match.group(2))

    def rotate(self, key_ref: str) -> int:
        key_ref = _require_key_ref(key_ref)
        with self._lock:
            versions = self._ensure_key(key_ref)
            version = max(versions) + 1
            versions[version] = self._wrap(os.urandom(32), key_ref, version)
            self._persist()
        return version

    def active_version(self, key_ref: str) -> int:
        key_ref = _require_key_ref(key_ref)
        with self._lock:
            return max(self._ensure_key(key_ref))

    def key_versions(self, key_ref: str) -> tuple[int, ...]:
        key_ref = _require_key_ref(key_ref)
        with self._lock:
            return tuple(sorted(self._ensure_key(key_ref)))

    def unwrap_for_test(self, key_ref: str, version: int, wrapped: bytes) -> bytearray:
        """Test hook: unwrap arbitrary key material (never used in production)."""

        return self._unwrap(wrapped, key_ref, version)


class VaultTransitKMS:
    """Vault transit signing (Ed25519); network failures are fail-closed."""

    def __init__(
        self,
        address: str,
        token: str,
        *,
        key_name: str = DEFAULT_VAULT_KEY_NAME,
        mount: str = DEFAULT_VAULT_MOUNT,
        client: httpx.Client | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        if not isinstance(address, str) or not address.startswith(("http://", "https://")):
            raise KmsConfigError("Vault address must be an http(s) URL")
        if not isinstance(token, str) or not token.strip():
            raise KmsConfigError("Vault token must not be empty")
        if KEY_NAME_RE.match(mount) is None:
            raise KmsConfigError(f"invalid Vault transit mount: {mount!r}")
        if KEY_NAME_RE.match(key_name) is None:
            raise KmsConfigError(f"invalid Vault key name: {key_name!r}")
        self._address = address.rstrip("/")
        self._token = token
        self._mount = mount
        self._key_name = key_name
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout_s, trust_env=False)
        self._ensured = False
        self.key_ref = f"vault://{mount}/{key_name}"

    @property
    def key_name(self) -> str:
        return self._key_name

    def _headers(self) -> dict[str, str]:
        return {"X-Vault-Token": self._token}

    def _request(
        self, method: str, path: str, *, json_body: dict[str, object] | None = None
    ) -> httpx.Response:
        url = f"{self._address}/v1/{self._mount}/{path}"
        try:
            return self._client.request(
                method, url, json=json_body, headers=self._headers(), timeout=10.0
            )
        except httpx.HTTPError as exc:
            raise KmsUnavailableError("Vault transit is unreachable") from exc

    def _ensure_key(self) -> None:
        if self._ensured:
            return
        response = self._request("GET", f"keys/{self._key_name}")
        if response.status_code == 404:
            created = self._request(
                "POST",
                f"keys/{self._key_name}",
                json_body={"type": "ed25519", "exportable": False},
            )
            if created.status_code not in (200, 204):
                raise KmsUnavailableError(
                    f"Vault key creation failed with status {created.status_code}"
                )
        elif response.status_code != 200:
            raise KmsUnavailableError(
                f"Vault key lookup failed with status {response.status_code}"
            )
        self._ensured = True

    def _require_key_ref(self, key_ref: str) -> None:
        if key_ref != self.key_ref:
            raise KmsConfigError(
                f"Vault KMS is bound to {self.key_ref!r}, not {key_ref!r}"
            )

    def sign(self, key_ref: str, payload: bytes) -> str:
        self._require_key_ref(key_ref)
        data = _require_bytes(payload)
        self._ensure_key()
        response = self._request(
            "POST",
            f"sign/{self._key_name}",
            json_body={"input": base64.b64encode(data).decode("ascii")},
        )
        if response.status_code != 200:
            raise KmsUnavailableError(f"Vault sign failed with status {response.status_code}")
        try:
            signature = response.json()["data"]["signature"]
        except (KeyError, TypeError, ValueError) as exc:
            raise KmsUnavailableError("Vault sign response is malformed") from exc
        if not isinstance(signature, str) or not signature:
            raise KmsUnavailableError("Vault sign returned no signature")
        return signature

    def verify(self, key_ref: str, payload: bytes, signature: str) -> bool:
        try:
            self._require_key_ref(key_ref)
            data = _require_bytes(payload)
        except (KmsError, ValidationError):
            return False
        if not isinstance(signature, str) or not signature:
            return False
        try:
            response = self._request(
                "POST",
                f"verify/{self._key_name}",
                json_body={
                    "input": base64.b64encode(data).decode("ascii"),
                    "signature": signature,
                },
            )
        except KmsUnavailableError:
            return False
        if response.status_code not in (200, 400):
            return False
        try:
            return bool(response.json()["data"]["valid"])
        except (KeyError, TypeError, ValueError):
            return False

    def rotate(self, key_ref: str) -> int:
        self._require_key_ref(key_ref)
        self._ensure_key()
        response = self._request("POST", f"keys/{self._key_name}/rotate")
        if response.status_code not in (200, 204):
            raise KmsUnavailableError(f"Vault rotate failed with status {response.status_code}")
        return self.active_version(key_ref)

    def active_version(self, key_ref: str) -> int:
        self._require_key_ref(key_ref)
        response = self._request("GET", f"keys/{self._key_name}")
        if response.status_code != 200:
            raise KmsUnavailableError(
                f"Vault key lookup failed with status {response.status_code}"
            )
        try:
            return int(response.json()["data"]["latest_version"])
        except (KeyError, TypeError, ValueError) as exc:
            raise KmsUnavailableError("Vault key response is malformed") from exc

    def aclose(self) -> None:
        if self._owns_client:
            self._client.close()


class KmsAnchorSigner:
    """Adapter exposing :class:`~services.apiserver.audit_anchor.AnchorSigner`."""

    def __init__(self, kms: SigningKMS, *, key_ref: str, signer_id: str) -> None:
        if not signer_id.strip():
            raise KmsConfigError("signer_id must not be empty")
        self._kms = kms
        self.key_ref = _require_key_ref(key_ref)
        self.signer_id = signer_id

    @property
    def kms(self) -> SigningKMS:
        return self._kms

    def sign(self, payload: bytes) -> str:
        return self._kms.sign(self.key_ref, payload)

    def verify(self, payload: bytes, signature: str) -> bool:
        return self._kms.verify(self.key_ref, payload, signature)

    def rotate(self) -> int:
        return self._kms.rotate(self.key_ref)


@dataclass(frozen=True)
class KmsSettings:
    provider: str = "local"
    key_ref: str = DEFAULT_KEY_REF
    master_key_b64: str = ""
    state_path: str = ""
    vault_addr: str = ""
    vault_token: str = ""
    vault_mount: str = DEFAULT_VAULT_MOUNT
    vault_key_name: str = DEFAULT_VAULT_KEY_NAME
    require_external: bool = False
    allow_dev_key: bool = False


def _truthy(value: str | None) -> bool:
    return bool(value and value.strip().lower() in {"1", "true", "yes", "on"})


def kms_settings_from_env(environ: Mapping[str, str] | None = None) -> KmsSettings:
    env = os.environ if environ is None else environ
    return KmsSettings(
        provider=(env.get("TIDAL_KMS_PROVIDER") or "local").strip().lower(),
        key_ref=(
            env.get("TIDAL_MERKLE_SIGNING_KEY_REF")
            or env.get("TIDAL_KMS_KEY_REF")
            or DEFAULT_KEY_REF
        ).strip(),
        master_key_b64=(env.get("TIDAL_KMS_MASTER_KEY_B64") or "").strip(),
        state_path=(env.get("TIDAL_KMS_STATE_PATH") or "").strip(),
        vault_addr=(env.get("TIDAL_KMS_VAULT_ADDR") or "").strip(),
        vault_token=(env.get("TIDAL_KMS_VAULT_TOKEN") or "").strip(),
        vault_mount=(env.get("TIDAL_KMS_VAULT_MOUNT") or DEFAULT_VAULT_MOUNT).strip(),
        vault_key_name=(
            env.get("TIDAL_KMS_VAULT_KEY_NAME") or DEFAULT_VAULT_KEY_NAME
        ).strip(),
        require_external=_truthy(env.get("TIDAL_KMS_REQUIRE_EXTERNAL")),
        allow_dev_key=_truthy(env.get("TIDAL_KMS_ALLOW_DEV_KEY")),
    )


def _decode_master_key(value: str) -> bytes:
    try:
        key = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise KmsConfigError("TIDAL_KMS_MASTER_KEY_B64 is not valid base64") from exc
    if len(key) != 32:
        raise KmsConfigError("TIDAL_KMS_MASTER_KEY_B64 must decode to 32 bytes")
    return key


def build_signing_kms(
    settings: KmsSettings, *, dev_secret: str = ""
) -> SigningKMS:
    """Build the configured KMS; production configuration is fail-closed."""

    if settings.provider == "vault":
        if not settings.vault_addr or not settings.vault_token:
            raise KmsConfigError(
                "Vault KMS requires TIDAL_KMS_VAULT_ADDR and TIDAL_KMS_VAULT_TOKEN"
            )
        return VaultTransitKMS(
            settings.vault_addr,
            settings.vault_token,
            key_name=settings.vault_key_name,
            mount=settings.vault_mount,
        )
    if settings.provider != "local":
        raise KmsConfigError(f"unknown KMS provider: {settings.provider!r}")
    if settings.master_key_b64:
        master = _decode_master_key(settings.master_key_b64)
    elif settings.require_external:
        raise KmsConfigError(
            "TIDAL_KMS_REQUIRE_EXTERNAL is set but no KMS master key is configured"
        )
    elif settings.allow_dev_key or dev_secret:
        seed = (dev_secret or "tidal-dev-kms").encode()
        master = hashlib.sha256(b"tidal-dev-kms|" + seed).digest()
        logger.warning("using development KMS key material (not for production)")
    else:
        master = secrets.token_bytes(32)
        logger.warning("using a process-local random KMS key (not for production)")
    return LocalEnvelopeKMS(
        master,
        state_path=settings.state_path or None,
        key_ref=settings.key_ref,
    )


def build_anchor_signer(
    *,
    environ: Mapping[str, str] | None = None,
    dev_secret: str = "",
    signer_id: str = "merkle-signer",
) -> KmsAnchorSigner:
    settings = kms_settings_from_env(environ)
    kms = build_signing_kms(settings, dev_secret=dev_secret)
    return KmsAnchorSigner(kms, key_ref=kms.key_ref, signer_id=signer_id)