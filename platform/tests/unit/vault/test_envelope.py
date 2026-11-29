"""T2: KMS envelope encryption (AAD binding, tamper evidence)."""

from __future__ import annotations

import base64

import pytest
from cryptography.exceptions import InvalidTag

from tidal.adapters.vault import LocalKMS, envelope_decrypt, envelope_encrypt
from tidal.errors import ValidationError

KEY = b"\x11" * 32


def test_local_kms_requires_32_byte_key():
    with pytest.raises(ValidationError):
        LocalKMS(b"short")
    with pytest.raises(ValidationError):
        LocalKMS("not-bytes")  # type: ignore[arg-type]


def test_local_kms_from_base64_ref():
    kms = LocalKMS.from_ref(base64.b64encode(KEY).decode())
    assert isinstance(kms, LocalKMS)
    with pytest.raises(ValidationError):
        LocalKMS.from_ref("!!!not-base64!!!")
    with pytest.raises(ValidationError):
        LocalKMS.from_ref(base64.b64encode(b"short").decode())


@pytest.mark.asyncio
async def test_generate_and_unwrap_data_key_roundtrip():
    kms = LocalKMS(KEY)
    dek, wrapped = await kms.generate_data_key(aad=b"cred-1")
    assert len(dek) == 32
    assert wrapped.startswith(b"\x01")
    unwrapped = await kms.unwrap_data_key(wrapped, aad=b"cred-1")
    assert bytes(unwrapped) == bytes(dek)


@pytest.mark.asyncio
async def test_unwrap_rejects_wrong_aad_and_tampering():
    kms = LocalKMS(KEY)
    _, wrapped = await kms.generate_data_key(aad=b"cred-1")
    with pytest.raises(InvalidTag):
        await kms.unwrap_data_key(wrapped, aad=b"cred-2")
    tampered = wrapped[:-1] + bytes([wrapped[-1] ^ 0x01])
    with pytest.raises(InvalidTag):
        await kms.unwrap_data_key(tampered, aad=b"cred-1")


@pytest.mark.asyncio
async def test_envelope_roundtrip_and_zeroizable_buffer():
    kms = LocalKMS(KEY)
    ciphertext, wrapped = await envelope_encrypt(kms, b"super-secret", aad=b"aad-1")
    assert b"super-secret" not in ciphertext
    plaintext = await envelope_decrypt(kms, ciphertext, wrapped, aad=b"aad-1")
    assert isinstance(plaintext, bytearray)
    assert bytes(plaintext) == b"super-secret"


@pytest.mark.asyncio
async def test_envelope_rejects_swapped_aad_and_tampered_ciphertext():
    kms = LocalKMS(KEY)
    ciphertext, wrapped = await envelope_encrypt(kms, b"super-secret", aad=b"aad-1")
    with pytest.raises(InvalidTag):
        await envelope_decrypt(kms, ciphertext, wrapped, aad=b"aad-2")
    tampered = ciphertext[:-1] + bytes([ciphertext[-1] ^ 0x01])
    with pytest.raises(InvalidTag):
        await envelope_decrypt(kms, tampered, wrapped, aad=b"aad-1")