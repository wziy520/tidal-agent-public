"""Read-only document extraction (md/txt/pdf/docx/xlsx) and docx rendering."""

from __future__ import annotations

import html
import io
import re
import zipfile

from tidal_runtime.errors import FatalError

EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF")
MACRO_MARKER = "vbaproject.bin"


def extract_text(media_type: str, data: bytes) -> str:
    if data.startswith(EXECUTABLE_MAGIC):
        raise FatalError("executable_file_rejected")
    if media_type in ("docx", "xlsx"):
        return _extract_ooxml(media_type, data)
    if media_type == "pdf":
        return _extract_pdf(data)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _extract_ooxml(media_type: str, data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise FatalError("invalid_ooxml") from exc
    with archive:
        names = archive.namelist()
        if any(MACRO_MARKER in name.lower() for name in names):
            raise FatalError("macro_file_rejected")
        target = (
            "word/document.xml"
            if media_type == "docx"
            else "xl/sharedStrings.xml"
        )
        if target not in names:
            return ""
        return _strip_xml(archive.read(target).decode("utf-8", errors="ignore"))


def _strip_xml(xml: str) -> str:
    with_breaks = re.sub(r"</w:p>|</t>|<w:br\s*/>", "\n", xml)
    return html.unescape(re.sub(r"<[^>]+>", " ", with_breaks)).strip()


def _extract_pdf(data: bytes) -> str:
    latin = data.decode("latin-1", errors="ignore")
    matches = re.findall(r"\((.*?)\)\s*Tj", latin, flags=re.S)
    if matches:
        return "\n".join(html.unescape(match) for match in matches)
    return re.sub(r"[^\x20-\x7e\n]+", " ", latin).strip()


def render_docx(markdown: str) -> bytes:
    """Minimal OOXML renderer (no external dependency)."""

    paragraphs = []
    for line in markdown.splitlines():
        style = ""
        text = line
        if line.startswith("## "):
            style = '<w:pPr><w:pStyle w:val="Heading2"/></w:pPr>'
            text = line[3:]
        elif line.startswith("# "):
            style = '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
            text = line[2:]
        escaped = html.escape(text)
        paragraphs.append(f"<w:p>{style}<w:r><w:t>{escaped}</w:t></w:r></w:p>")
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(paragraphs)}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()