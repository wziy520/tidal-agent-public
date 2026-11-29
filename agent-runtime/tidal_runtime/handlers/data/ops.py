"""Pure data-processing operations: dedup, PII, quality, aggregate."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from tidal_runtime.canonical import sha256_json
from tidal_runtime.handlers.common import mask_value

TOKEN_RE = re.compile(r"\w+")


def simhash(text: str, bits: int = 64) -> int:
    vector = [0] * bits
    for token in TOKEN_RE.findall(text.lower()):
        digest = int(sha256_json({"t": token})[:16], 16)
        for bit in range(bits):
            vector[bit] += 1 if (digest >> bit) & 1 else -1
    value = 0
    for bit in range(bits):
        if vector[bit] > 0:
            value |= 1 << bit
    return value


def hamming(a: int, b: int) -> int:
    return int(a ^ b).bit_count()


def is_near_duplicate(
    candidate: int, existing: Sequence[int], threshold: float, bits: int = 64
) -> bool:
    limit = int((1.0 - threshold) * bits)
    return any(hamming(candidate, other) <= limit for other in existing)


def row_key(row: Mapping[str, Any]) -> str:
    return sha256_json(dict(row))


def mask_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    masked = mask_value(dict(row))
    changed = sum(
        1
        for key, value in row.items()
        if masked.get(key) != value
    )
    return masked, changed


def update_quality(state: dict[str, Any], rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    updated = {
        "rows": int(state.get("rows", 0)),
        "fields": int(state.get("fields", 0)),
        "empty_fields": int(state.get("empty_fields", 0)),
        "empty_by_field": dict(state.get("empty_by_field", {})),
    }
    for row in rows:
        updated["rows"] += 1
        for key, value in row.items():
            updated["fields"] += 1
            if value is None or value == "":
                updated["empty_fields"] += 1
                updated["empty_by_field"][key] = (
                    updated["empty_by_field"].get(key, 0) + 1
                )
    return updated


def update_aggregate(
    state: dict[str, Any], rows: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    updated = {key: dict(value) for key, value in state.items()}
    for row in rows:
        for key, value in row.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            entry = updated.setdefault(
                key, {"count": 0, "sum": 0.0, "min": value, "max": value}
            )
            entry["count"] += 1
            entry["sum"] = float(entry["sum"]) + float(value)
            entry["min"] = min(entry["min"], value)
            entry["max"] = max(entry["max"], value)
    for entry in updated.values():
        entry["sum"] = float(entry["sum"])
        if entry["count"]:
            entry["mean"] = entry["sum"] / entry["count"]
    return updated


def parse_rows(text: str, *, csv_mode: bool) -> list[dict[str, Any]]:
    if csv_mode:
        return [dict(row) for row in csv.DictReader(io.StringIO(text))]
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if isinstance(value, dict):
            rows.append(value)
    return rows


def to_csv(rows: Sequence[Mapping[str, Any]]) -> bytes:
    if not rows:
        return b""
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(dict(row))
    return buffer.getvalue().encode("utf-8")


def to_jsonl(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return b"".join(
        (json.dumps(dict(row), sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        for row in rows
    )


# ---------------------------------------------------------------------------
# classify / extract transforms (US-233 ticket triage, US-246 reporting)
# ---------------------------------------------------------------------------

DEFAULT_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("账务", ("退款", "退货", "发票", "支付", "账单", "对账", "报销", "金额")),
    ("账号", ("登录", "密码", "权限", "账号", "账户", "认证", "锁定")),
    ("故障", ("崩溃", "报错", "异常", "失败", "错误", "不可用", "超时", "宕机")),
    ("投诉", ("投诉", "差评", "不满", "态度", "赔偿")),
    ("咨询", ("咨询", "如何", "请问", "怎么", "是否", "能否")),
)
MANUAL_CATEGORY = "待人工分类"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)(?:1[3-9]\d{9}|0\d{2,3}-?\d{7,8})(?!\d)")
_AMOUNT_RE = re.compile(
    r"(?:[¥￥$]\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?\s*(?:元|万元|RMB|CNY|USD))"
)
_DATE_RE = re.compile(
    r"(?<!\d)(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}月\d{1,2}日)(?!\d)"
)
_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,}[A-Z0-9]*[-_]?\d{4,}(?![A-Za-z0-9])")

EXTRACT_KINDS = ("email", "phone", "amount", "date", "id")


def row_text(row: Mapping[str, Any], fields: Sequence[str] | None = None) -> str:
    """Deterministic text projection used by classification/extraction."""

    values = (
        [row.get(field) for field in fields] if fields else list(row.values())
    )
    return " ".join(str(value) for value in values if value not in (None, ""))


def _score_label(text: str, label: str) -> int:
    lowered = text.lower()
    label_text = label.strip().lower()
    if not label_text:
        return 0
    if label_text in lowered:
        return 3
    tokens = [token for token in TOKEN_RE.findall(label_text) if len(token) > 1]
    return sum(1 for token in set(tokens) if token in lowered)


def classify_row(
    row: Mapping[str, Any],
    *,
    labels: Sequence[str] | None = None,
    text_fields: Sequence[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return a classified copy plus whether a human must confirm.

    Explicit ``labels`` are scored by exact phrase/token matches.  Without
    labels the deterministic ticket taxonomy (billing/account/fault/...)
    applies.  A zero-score result is never silently guessed: it is labelled
    ``待人工分类`` and flagged for review, which keeps the transform useful for
    dashboards without inventing confidence.
    """

    text = row_text(row, text_fields)
    declared = [str(label).strip() for label in (labels or []) if str(label).strip()]
    best_label: str | None = None
    best_score = 0
    if declared:
        for label in declared:
            score = _score_label(text, label)
            if score > best_score:
                best_label, best_score = label, score
    else:
        for label, keywords in DEFAULT_CATEGORY_KEYWORDS:
            score = sum(text.count(keyword) for keyword in keywords)
            if score > best_score:
                best_label, best_score = label, score
    if best_label is None:
        category, confidence = MANUAL_CATEGORY, 0.0
        needs_review = True
    else:
        category = best_label
        confidence = min(0.95, 0.55 + 0.1 * best_score)
        needs_review = False
    updated = dict(row)
    updated["category"] = category
    updated["category_confidence"] = round(confidence, 2)
    updated["needs_manual_review"] = needs_review
    return updated, needs_review


def extract_row(
    row: Mapping[str, Any],
    *,
    fields: Sequence[str] | None = None,
    text_fields: Sequence[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Extract deterministic entities (email/phone/amount/date/id) from a row."""

    text = row_text(row, text_fields)
    wanted = [kind for kind in (fields or EXTRACT_KINDS) if kind in EXTRACT_KINDS]
    patterns = {
        "email": _EMAIL_RE,
        "phone": _PHONE_RE,
        "amount": _AMOUNT_RE,
        "date": _DATE_RE,
        "id": _ID_RE,
    }
    extracted: dict[str, list[str]] = {}
    total = 0
    for kind in wanted:
        found = sorted({match.group(0).strip() for match in patterns[kind].finditer(text)})
        if found:
            extracted[kind] = found
            total += len(found)
    updated = dict(row)
    updated["extracted"] = extracted
    updated["extracted_count"] = total
    return updated, total


# ---------------------------------------------------------------------------
# Minimal XLSX writer (stdlib only; ticket-classify defaults to xlsx)
# ---------------------------------------------------------------------------

_XLSX_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""
_XLSX_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
_XLSX_WORKBOOK = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
_XLSX_WORKBOOK_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""


def _xml_text(value: Any) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _cell(column: int, row_index: int, value: Any) -> str:
    reference = f"{chr(65 + column) if column < 26 else 'A' + chr(65 + column - 26)}{row_index}"
    if isinstance(value, bool):
        return f'<c r="{reference}" t="b"><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{reference}"><v>{value}</v></c>'
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return (
        f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
        f"{_xml_text(value)}</t></is></c>"
    )


def to_xlsx(rows: Sequence[Mapping[str, Any]], *, sheet: str = "Sheet1") -> bytes:
    """Write a single-sheet workbook with inline strings (no dependencies).

    The runtime image intentionally ships no spreadsheet library, but ticket
    classification and financial summaries must be clickable deliverables.
    This writer produces the OOXML minimum Excel/LibreOffice accept.
    """

    import io as _io
    import zipfile

    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(str(key))
    sheet_rows: list[str] = []
    if fieldnames:
        sheet_rows.append(
            "<row r=\"1\">"
            + "".join(_cell(index, 1, name) for index, name in enumerate(fieldnames))
            + "</row>"
        )
    for row_index, row in enumerate(rows, start=2):
        sheet_rows.append(
            f'<row r="{row_index}">'
            + "".join(
                _cell(index, row_index, row.get(name))
                for index, name in enumerate(fieldnames)
            )
            + "</row>"
        )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
    )
    buffer = _io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _XLSX_CONTENT_TYPES)
        archive.writestr("_rels/.rels", _XLSX_RELS)
        archive.writestr("xl/workbook.xml", _XLSX_WORKBOOK)
        archive.writestr("xl/_rels/workbook.xml.rels", _XLSX_WORKBOOK_RELS)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buffer.getvalue()