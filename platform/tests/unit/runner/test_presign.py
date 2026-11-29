"""T11-03 runner side: prefix-bound presigned URLs."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.runner.models import PresignRequest
from services.runner.presign import PresignService
from tests.unit.runner.conftest import TASK_ID
from tidal.errors import ValidationError


class Signer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int]] = []

    async def presign_put(self, key: str, size: int, ttl_s: int) -> str:
        self.calls.append((key, size, ttl_s))
        return f"https://s3.example/{key}?sig=x"

    async def presign_get(self, key: str, ttl_s: int) -> str:
        self.calls.append((key, 0, ttl_s))
        return f"https://s3.example/{key}?sig=get"


def _service(signer: Signer | None = None) -> tuple[PresignService, Signer]:
    signer = signer or Signer()
    return (
        PresignService(
            signer=signer,
            bucket="tidal-artifacts",
            ttl_s=900,
            max_file_bytes=1024,
            max_total_bytes=4096,
        ),
        signer,
    )


async def test_relative_key_binds_prefix() -> None:
    service, signer = _service()
    response = await service.presign(
        PresignRequest(
            task_id=TASK_ID, tenant_id="10086", key="artifacts/fix.patch", size=10
        )
    )
    expected = f"tidal-artifacts/tenants/10086/{TASK_ID}/artifacts/fix.patch"
    assert signer.calls == [(expected, 10, 900)]
    assert response.key == expected
    assert response.expires_in == 900


async def test_custom_tenant_prefix__binds_prefix() -> None:
    signer = Signer()
    service = PresignService(
        signer=signer,
        bucket="tidal-artifacts",
        tenant_prefix="orgs",
        ttl_s=900,
        max_file_bytes=1024,
        max_total_bytes=4096,
    )
    response = await service.presign(
        PresignRequest(
            task_id=TASK_ID, tenant_id="10086", key="artifacts/fix.patch", size=10
        )
    )
    assert response.key == f"tidal-artifacts/orgs/10086/{TASK_ID}/artifacts/fix.patch"


async def test_checkpoint_key_allowed() -> None:
    service, signer = _service()
    await service.presign(
        PresignRequest(
            task_id=TASK_ID,
            tenant_id="10086",
            key="checkpoints/latest.json",
            size=10,
        )
    )
    assert signer.calls[0][0].endswith("checkpoints/latest.json")


@pytest.mark.parametrize(
    "key",
    [
        "../escape",
        "/etc/passwd",
        "artifacts/../../other",
        "artifacts\\evil",
        "",
    ],
)
async def test_traversal_rejected(key: str) -> None:
    service, signer = _service()
    with pytest.raises((ValidationError, PydanticValidationError)):
        await service.presign(
            PresignRequest(
                task_id=TASK_ID, tenant_id="10086", key=key, size=1
            )
        )
    assert signer.calls == []


async def test_cross_tenant_prefix_rejected() -> None:
    service, signer = _service()
    with pytest.raises(ValidationError):
        await service.presign(
            PresignRequest(
                task_id=TASK_ID,
                tenant_id="10086",
                key="tidal-artifacts/tenants/9999/other/artifacts/x",
                size=1,
            )
        )
    assert signer.calls == []


async def test_file_size_limit() -> None:
    service, _signer = _service()
    with pytest.raises(ValidationError):
        await service.presign(
            PresignRequest(
                task_id=TASK_ID, tenant_id="10086", key="artifacts/x", size=2048
            )
        )