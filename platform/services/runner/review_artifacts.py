"""Produce the review-workbench artifact cache from a terminal task.

The review card (Spec 15 §1) shows ``diff_summary``, ``ai_self_review`` and a
``document_preview``.  Before this producer those fields only ever came from
task params, so a real run rendered "result at s3://...".  The runner already
collects the immutable manifest after a successful Job; this hook reads the
manifest and the small text artifacts it references, then writes:

* ``task:artifacts:<task_id>`` (the same key the API reads), and
* per-artifact previews so the detail drawer lists real files.

Failures never rewind a successful task: the hook logs and returns.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from tidal.models import Task
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

DEFAULT_CACHE_PREFIX = "task:artifacts:"
DEFAULT_TTL_S = 7 * 24 * 3600
MAX_TEXT_ARTIFACTS = 20

_TEXT_SUFFIXES = (
    ".md",
    ".txt",
    ".diff",
    ".patch",
    ".log",
    ".json",
    ".jsonl",
    ".csv",
    ".yaml",
    ".yml",
    ".html",
    ".sql",
)
_DIFF_NAME = re.compile(r"(^|[/_.-])(diff|patch)([/_.-]|$)", re.IGNORECASE)
_SUMMARY_NAME = re.compile(
    r"(summary|review|report|self_review)", re.IGNORECASE
)
_PREVIEW_NAME = re.compile(r"(output|report|result)", re.IGNORECASE)


def _name_of(row: dict[str, Any]) -> str:
    return str(row.get("name") or row.get("path") or "")


def _text_suffix(name: str) -> bool:
    return name.lower().endswith(_TEXT_SUFFIXES)


def _artifact_rows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    raw = manifest.get("files")
    if not isinstance(raw, list):
        raw = manifest.get("artifacts")
    rows: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        name = _name_of(item)
        uri = str(item.get("uri") or "")
        if not name or not uri:
            continue
        rows.append(
            {
                "name": name,
                "path": str(item.get("path") or name),
                "kind": "file",
                "size": int(item.get("size") or 0),
                "sha256": str(item.get("sha256") or ""),
                "uri": uri,
            }
        )
    return rows


class TaskArtifactCacheProducer:
    """Terminal hook: persist manifest + previews for the review workbench."""

    def __init__(
        self,
        redis: Any,
        reader: Any,
        *,
        key_prefix: str = DEFAULT_CACHE_PREFIX,
        ttl_s: int = DEFAULT_TTL_S,
        max_preview_bytes: int = 256 * 1024,
        max_chars: int = 10_000,
        clock: Any = None,
    ) -> None:
        self._redis = redis
        self._reader = reader
        self._key_prefix = key_prefix
        self._ttl_s = ttl_s
        self._max_preview_bytes = max_preview_bytes
        self._max_chars = max_chars
        self._clock = clock or (lambda: datetime.now(UTC))

    async def __call__(self, task: Task) -> None:
        if task.state is not TaskState.SUCCEEDED or not task.result_uri:
            return
        try:
            manifest = await self._load_manifest(task.result_uri)
            artifacts = _artifact_rows(manifest)
            texts = await self._load_texts(artifacts)
            payload = self._payload(task, manifest, artifacts, texts)
            await self._redis.setex(
                f"{self._key_prefix}{task.id}",
                self._ttl_s,
                json.dumps(payload, ensure_ascii=False, default=str),
            )
        except Exception:  # noqa: BLE001 - cache production never rewinds a task
            logger.warning(
                "review_artifact_cache_failed",
                extra={"task_id": task.id},
                exc_info=True,
            )

    async def _read(self, uri: str) -> bytes:
        getter = getattr(self._reader, "get_bytes", None)
        if not callable(getter):
            getter = getattr(self._reader, "get", None)
        if not callable(getter):
            raise AttributeError("artifact reader has no get/get_bytes")
        return await getter(uri)

    async def _load_manifest(self, uri: str) -> dict[str, Any]:
        raw = await self._read(uri)
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}

    async def _load_texts(
        self, artifacts: list[dict[str, Any]]
    ) -> dict[str, str]:
        texts: dict[str, str] = {}
        for row in artifacts[:MAX_TEXT_ARTIFACTS]:
            name = row["name"]
            if not _text_suffix(name) or row["size"] > self._max_preview_bytes:
                continue
            try:
                raw = await self._read(row["uri"])
            except Exception:  # noqa: BLE001 - individual files degrade
                continue
            try:
                texts[name] = raw.decode("utf-8")[: self._max_chars]
            except UnicodeDecodeError:
                continue
        return texts

    def _payload(
        self,
        task: Task,
        manifest: dict[str, Any],
        artifacts: list[dict[str, Any]],
        texts: dict[str, str],
    ) -> dict[str, Any]:
        diff = self._first_text(texts, _DIFF_NAME)
        summary = self._first_text(texts, _SUMMARY_NAME) or self._instruction(task)
        preview = self._first_text(texts, _PREVIEW_NAME) or self._first_text(
            texts, None
        )
        rows = []
        for row in artifacts:
            entry = dict(row)
            text = texts.get(row["name"])
            if text:
                entry["preview"] = text
                if _DIFF_NAME.search(row["name"]):
                    entry["diff"] = text
            rows.append(entry)
        payload: dict[str, Any] = {
            "manifest": manifest,
            "artifacts": rows,
            "result_uri": task.result_uri,
            "generated_at": self._clock().isoformat(),
        }
        if diff:
            payload["diff_summary"] = diff
        if summary:
            payload["ai_self_review"] = summary
        if preview:
            payload["document_preview"] = preview
        return payload

    def _first_text(self, texts: dict[str, str], pattern: Any) -> str | None:
        for name, text in texts.items():
            if not text.strip():
                continue
            if pattern is None or pattern.search(name):
                return text
        return None

    @staticmethod
    def _instruction(task: Task) -> str | None:
        params = task.params if isinstance(task.params, dict) else {}
        original = params.get("original_params")
        for source in (params, original if isinstance(original, dict) else {}):
            value = source.get("instruction")
            if isinstance(value, str) and value.strip():
                return value[:10_000]
        return None


__all__ = ["TaskArtifactCacheProducer"]