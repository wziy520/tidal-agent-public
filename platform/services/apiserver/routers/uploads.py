"""Console file uploads (multipart -> tenant artifact prefix)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Request, UploadFile

from services.apiserver.auth.deps import require_roles, require_tenant_scope
from services.apiserver.auth.jwt import Principal
from services.apiserver.envelopes import json_response, ok
from services.apiserver.services.uploads import UploadService
from tidal.errors import ValidationError

router = APIRouter(prefix="/uploads", tags=["uploads"])


@router.post("", status_code=201, summary="Upload a file for task parameters")
async def upload_file(
    request: Request,
    file: Annotated[UploadFile, File()],
    principal: Annotated[
        Principal, Depends(require_roles("employee", "tenant-admin", "platform-admin"))
    ],
    tenant_id: Annotated[str, Depends(require_tenant_scope)],
):
    service: UploadService = request.app.state.upload_service
    limit = service.max_bytes
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValidationError("uploaded file exceeds the maximum size")
        chunks.append(chunk)
    result = await service.save(
        tenant_id=tenant_id,
        filename=file.filename,
        content=b"".join(chunks),
    )
    return json_response(ok(result), status_code=201)