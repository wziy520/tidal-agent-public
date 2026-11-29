"""Conservative read-only SQL guard (no sqlglot dependency in the image)."""

from __future__ import annotations

import re

from tidal_runtime.errors import FatalError

FORBIDDEN = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "TRUNCATE",
    "CREATE",
    "GRANT",
    "REVOKE",
    "MERGE",
    "CALL",
    "INTO",
    "COPY",
}
ALLOWED_LEADING = {"SELECT", "WITH"}


def _strip_strings_and_comments(sql: str) -> str:
    output: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        nxt = sql[index + 1] if index + 1 < length else ""
        if char == "-" and nxt == "-":
            while index < length and sql[index] != "\n":
                output.append(" ")
                index += 1
            continue
        if char == "/" and nxt == "*":
            index += 2
            while index < length - 1 and not (sql[index] == "*" and sql[index + 1] == "/"):
                output.append(" ")
                index += 1
            output.append(" ")
            index += 2
            continue
        if char in ("'", '"', "`"):
            quote = char
            output.append(" ")
            index += 1
            while index < length:
                if sql[index] == quote:
                    if quote == "'" and index + 1 < length and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                if sql[index] == "\\" and index + 1 < length:
                    index += 1
                output.append(" ")
                index += 1
            continue
        output.append(char)
        index += 1
    return "".join(output)


def assert_read_only(sql: str) -> None:
    cleaned = _strip_strings_and_comments(sql)
    statements = [part for part in cleaned.split(";") if part.strip()]
    if len(statements) != 1:
        raise FatalError("read_only_violation")
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", statements[0].upper())
    if not tokens or tokens[0] not in ALLOWED_LEADING:
        raise FatalError("read_only_violation")
    for token in tokens:
        if token in FORBIDDEN:
            raise FatalError("read_only_violation")