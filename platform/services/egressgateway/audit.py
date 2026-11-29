"""Append-only egress audit events (evidence for every allow/deny decision).

``JsonlEgressAuditSink`` persists a hash-chained JSON line per decision and
fsyncs it, so an observer can prove that no allow/deny event was dropped
between the policy engine and durable storage.  A corrupt chain fails closed at
construction time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "AuditSink",
    "EgressAuditEvent",
    "JsonlEgressAuditSink",
    "MemoryEgressAuditSink",
]

GENESIS_CHAIN = "0" * 64


class EgressAuditEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts: datetime = Field(default_factory=lambda: datetime.now(UTC))
    uid: str
    tenant_id: str
    task_id: str | None = None
    method: str
    url: str
    host: str
    port: int
    sni: str | None = None
    resolved_ips: tuple[str, ...] = ()
    request_bytes: int = 0
    decision: str
    reason: str
    layer: str = "L3"
    dlp_findings: tuple[str, ...] = ()
    policy_version: str = "egress-v1"


class AuditSink(Protocol):
    async def append(self, event: EgressAuditEvent) -> None: ...


class MemoryEgressAuditSink:
    """Local append-only sink; production replaces it with WORM storage."""

    def __init__(self) -> None:
        self.events: list[EgressAuditEvent] = []

    async def append(self, event: EgressAuditEvent) -> None:
        self.events.append(event)

class JsonlEgressAuditSink:
    """Durable hash-chained audit sink (one JSON object per line)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._prev_hash = self._load_tail()
        # A corrupt *middle* line would be invisible to a tail-only check;
        # verify the full chain at startup (fail closed).
        if not self.verify():
            raise ValueError("egress audit log hash chain is broken")

    @property
    def path(self) -> Path:
        return self._path

    @property
    def prev_hash(self) -> str:
        return self._prev_hash

    def _load_tail(self) -> str:
        if not self._path.exists():
            return GENESIS_CHAIN
        last = ""
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    last = line
        if not last:
            return GENESIS_CHAIN
        try:
            document = json.loads(last)
            digest = document["hash"]
            previous = document["prev_hash"]
            payload = document["event"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError("egress audit log tail is corrupt") from exc
        expected = self._digest(previous, payload)
        if not isinstance(digest, str) or digest != expected:
            raise ValueError("egress audit log hash chain is broken")
        return digest

    @staticmethod
    def _digest(prev_hash: str, event: dict) -> str:
        canonical = json.dumps(
            {"prev_hash": prev_hash, "event": event},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        return hashlib.sha256(canonical).hexdigest()

    async def append(self, event: EgressAuditEvent) -> None:
        payload = event.model_dump(mode="json")
        async with self._lock:
            digest = self._digest(self._prev_hash, payload)
            line = json.dumps(
                {"prev_hash": self._prev_hash, "event": payload, "hash": digest},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            descriptor = os.open(
                self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
            )
            try:
                with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                raise
            self._prev_hash = digest

    def verify(self) -> bool:
        """Recompute the chain from disk (used by drills and readiness)."""

        previous = GENESIS_CHAIN
        if not self._path.exists():
            return True
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    document = json.loads(line)
                    event = document["event"]
                    stored = document["hash"]
                    declared_previous = document["prev_hash"]
                except (json.JSONDecodeError, KeyError, TypeError):
                    return False
                if declared_previous != previous:
                    return False
                if stored != self._digest(previous, event):
                    return False
                previous = stored
        return True
