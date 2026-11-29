"""Append-only audit hash chain helpers.

``hash = sha256(prev_hash + "|" + canonical_json(content))``.  Any out-of-band
edit of a stored payload breaks verification of that row and every later row.
The chain is pure domain logic so both memory and PG adapters share it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from tidal.errors import ValidationError
from tidal.models import GENESIS_HASH, AuditEntry

__all__ = [
    "GENESIS_HASH",
    "compute_audit_hash",
    "entry_with_hash",
    "verify_chain",
]


def _canonical_content(entry: AuditEntry) -> str:
    try:
        return json.dumps(
            {
                "entry_id": entry.entry_id,
                "tenant_id": entry.tenant_id,
                "actor": entry.actor,
                "action": entry.action,
                "target": entry.target,
                "payload": entry.payload,
                "ts": entry.ts.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        # P3-4: a ``default=str`` hash depended on object repr/version and made
        # chain verification produce false positives.  Only pure JSON payloads
        # may enter the chain.
        raise ValidationError(
            "audit payload must contain only JSON-serializable values"
        ) from exc


def compute_audit_hash(prev_hash: str, entry: AuditEntry) -> str:
    """Return the hex digest chaining ``entry`` after ``prev_hash``."""

    material = f"{prev_hash}|{_canonical_content(entry)}".encode()
    return hashlib.sha256(material).hexdigest()


def entry_with_hash(entry: AuditEntry, prev_hash: str) -> AuditEntry:
    """Return a copy of ``entry`` with ``prev_hash`` and ``hash`` filled in."""

    return entry.model_copy(
        update={
            "prev_hash": prev_hash,
            "hash": compute_audit_hash(prev_hash, entry),
        }
    )


def verify_chain(entries: Sequence[AuditEntry]) -> bool:
    """Verify ordering, linkage and content hashes of a complete chain."""

    prev = GENESIS_HASH
    for entry in entries:
        if entry.prev_hash != prev:
            return False
        if entry.hash != compute_audit_hash(prev, entry):
            return False
        prev = entry.hash
    return True