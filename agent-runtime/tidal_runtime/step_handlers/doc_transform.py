"""doc_transform: structured extraction and rendering (md/txt/docx/html/json).

Reuses the runtime document extractor (macro/executable rejection, OOXML
parsing) and applies a watermark.  Source documents are never persisted.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.doc.extract import extract_text, render_docx
from tidal_runtime.step_handlers.base import (
    as_bytes,
    canonical_bytes,
    failure,
    lookup_context,
    resolved_inputs,
)

_MISSING = object()

MAX_SOURCE_BYTES = 50 * 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SOURCE_SCHEMES = ("s3://", "files://", "memory://", "artifact://", "https://")
FORMATS_BY_SUFFIX = {
    ".docx": "docx",
    ".pdf": "pdf",
    ".md": "md",
    ".markdown": "md",
    ".html": "html",
    ".htm": "html",
    ".json": "json",
    ".txt": "txt",
}


def render_pdf(text: str) -> bytes:
    """Render plain text into a minimal, valid single-page PDF 1.4 document."""

    def escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    lines = [line[:110] for line in text.splitlines() or [""]]
    content = ["BT", "/F1 11 Tf", "72 760 Td", "14 TL"]
    for line in lines[:52]:
        content.append(f"({escape(line)}) Tj T*")
    content.append("ET")
    stream = "\n".join(content).encode("latin-1", errors="replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode())
        pdf.extend(body)
        pdf.extend(b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n"
        ).encode()
    )
    return bytes(pdf)


class DocTransformHandler:
    name = "doc_transform"

    def __init__(self, max_source_bytes: int = MAX_SOURCE_BYTES) -> None:
        self._max_source_bytes = max_source_bytes

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            sources = self._sources(inputs, ctx)
            formats = inputs.get("formats") or {}
            if isinstance(formats, Mapping):
                requested = formats.get("to") or formats.get("format")
            else:
                requested = formats
            target_format = str(
                requested or inputs.get("format") or "txt"
            ).lower()
            target_format = {
                "structured_json": "json",
                "structured": "json",
                "plain": "txt",
                "text": "txt",
            }.get(target_format, target_format)
            watermark = inputs.get("watermark")
            texts: list[tuple[str, str]] = []
            for index, source in enumerate(sources):
                name, media_type, data = await self._load(source, ctx, index)
                if len(data) > self._max_source_bytes:
                    raise FatalError("source document is too large")
                text = extract_text(media_type, data)
                if watermark:
                    text = f"{watermark}\n\n{text}"
                texts.append((name, text))
            declared = [str(name) for name in step.outputs]
            documents: list[dict[str, Any]] = []
            outputs: dict[str, Any] = {}
            if declared:
                if not texts:
                    raise FatalError("doc_transform requires at least one source")
                for index, output_name in enumerate(declared):
                    if not SAFE_NAME.match(output_name) or ".." in output_name:
                        raise FatalError(f"invalid document output name: {output_name}")
                    source_name, text = (
                        texts[index] if index < len(texts) else texts[-1]
                    )
                    output_format = self._format_for(output_name, target_format)
                    rendered = self._render_named(text, output_format, output_name)
                    uri = await self._store(ctx, output_name, rendered)
                    outputs[output_name] = uri
                    documents.append(
                        {
                            "name": output_name,
                            "uri": uri,
                            "size": len(rendered),
                            "format": output_format,
                            "source": source_name,
                        }
                    )
                return StepResult.ok(
                    {**outputs, "documents": documents, "formats": [target_format]},
                    artifacts={item["name"]: item["uri"] for item in documents},
                    detail={"sources": len(sources), "declared": len(declared)},
                )
            for index, (source_name, text) in enumerate(texts):
                rendered, output_name = self._render(
                    text, target_format, source_name, index
                )
                uri = await self._store(ctx, output_name, rendered)
                documents.append(
                    {
                        "name": output_name,
                        "uri": uri,
                        "size": len(rendered),
                        "format": target_format,
                    }
                )
            return StepResult.ok(
                {"documents": documents, "formats": [target_format]},
                detail={"sources": len(sources)},
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - conversion failures retry
            return StepResult.retryable(str(exc) or "doc_transform failed")

    @staticmethod
    def _sources(inputs: Mapping[str, Any], ctx: Any) -> list[Any]:
        controls = {
            "format",
            "formats",
            "target",
            "watermark",
            "output_formats",
            "source_format",
        }
        raw: Any = None
        for key in ("sources", "artifacts", "inputs"):
            if inputs.get(key) is not None:
                raw = inputs[key]
                break
        if raw is None:
            raw = {
                str(key): value
                for key, value in inputs.items()
                if str(key) not in controls and value is not None
            }
        if isinstance(raw, Mapping):
            entries: list[Any] = []
            for name, value in raw.items():
                if str(name) in controls:
                    continue
                entries.extend(
                    DocTransformHandler._resolve_sources(
                        value, ctx, fallback_name=str(name)
                    )
                )
            return entries
        return DocTransformHandler._resolve_sources(raw, ctx, fallback_name="document")

    @staticmethod
    def _resolve_sources(value: Any, ctx: Any, *, fallback_name: str) -> list[Any]:
        if isinstance(value, (list, tuple)):
            entries: list[Any] = []
            for index, item in enumerate(value):
                entries.extend(
                    DocTransformHandler._resolve_sources(
                        item, ctx, fallback_name=f"{fallback_name}-{index}"
                    )
                )
            return entries
        if isinstance(value, Mapping):
            return [value]
        if isinstance(value, (bytes, bytearray)):
            return [{"name": f"{fallback_name}.txt", "data": bytes(value)}]
        if isinstance(value, str):
            if value.startswith(SOURCE_SCHEMES):
                name = value.rsplit("/", 1)[-1] or fallback_name
                return [{"name": name, "uri": value}]
            found = lookup_context(ctx, value, _MISSING)
            if found is not _MISSING and found is not value:
                return [{"name": f"{fallback_name}.txt", "data": as_bytes(found)}]
            return [value]
        raise FatalError("invalid doc_transform source")

    @staticmethod
    async def _load(source: Any, ctx: Any, index: int) -> tuple[str, str, bytes]:
        if isinstance(source, (bytes, bytearray)):
            return f"document-{index}.txt", "txt", bytes(source)
        if isinstance(source, str):
            return f"document-{index}.md", "md", source.encode("utf-8")
        if not isinstance(source, Mapping):
            raise FatalError("invalid doc_transform source")
        name = str(source.get("name") or f"document-{index}")
        if not SAFE_NAME.match(name) or ".." in name:
            raise FatalError("invalid document name")
        media_type = str(source.get("media_type") or Path(name).suffix.lstrip(".") or "txt")
        data = source.get("data")
        if data is None and source.get("uri"):
            if getattr(ctx, "objects", None) is None:
                raise FatalError("object store is not available")
            data = await ctx.objects.get_uri(str(source["uri"]))
        if data is None:
            raise FatalError(f"source {name} has no data or uri")
        return name, media_type.lower(), as_bytes(data)

    @staticmethod
    def _render(
        text: str, target_format: str, name: str, index: int
    ) -> tuple[bytes, str]:
        stem = Path(name).stem or f"document-{index}"
        if target_format in {"txt", "text", "plain"}:
            return text.encode("utf-8"), f"{stem}.txt"
        if target_format in {"md", "markdown"}:
            return f"# {stem}\n\n{text}".encode(), f"{stem}.md"
        if target_format == "docx":
            return render_docx(text), f"{stem}.docx"
        if target_format == "pdf":
            return render_pdf(text), f"{stem}.pdf"
        if target_format in {"html", "htm"}:
            body = html.escape(text)
            return (
                f"<!doctype html><html><body><pre>{body}</pre></body></html>".encode(),
                f"{stem}.html",
            )
        if target_format == "json":
            return canonical_bytes({"text": text}), f"{stem}.json"
        raise FatalError(f"unsupported document format: {target_format}")

    @staticmethod
    def _format_for(name: str, default: str) -> str:
        suffix = Path(name).suffix.lower()
        return FORMATS_BY_SUFFIX.get(suffix, default)

    @staticmethod
    def _render_named(text: str, output_format: str, name: str) -> bytes:
        stem = Path(name).stem or "document"
        if output_format in {"txt", "text", "plain"}:
            return text.encode("utf-8")
        if output_format in {"md", "markdown"}:
            return f"# {stem}\n\n{text}".encode()
        if output_format == "docx":
            return render_docx(text)
        if output_format in {"html", "htm"}:
            body = html.escape(text)
            return f"<!doctype html><html><body><pre>{body}</pre></body></html>".encode()
        if output_format == "json":
            return canonical_bytes({"text": text})
        if output_format == "pdf":
            return render_pdf(text)
        raise FatalError(f"unsupported document format: {output_format}")

    @staticmethod
    async def _store(ctx: Any, name: str, data: bytes) -> str:
        artifacts = getattr(ctx, "artifacts", None)
        if artifacts is not None and hasattr(artifacts, "put"):
            return await artifacts.put(name, data)
        objects = getattr(ctx, "objects", None)
        if objects is None:
            raise FatalError("no artifact store available")
        return await objects.put(f"artifacts/{name}", data)