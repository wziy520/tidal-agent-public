"""Append-only decision log without raw sensitive subject attributes.

Only the decision id, input hash, policy version and result are retained;
nationality, residency and license ids never enter this log (E1-T4, Spec 10
§1.3).  The hash chain / WORM anchoring belongs to E2's audit subsystem.
"""

from __future__ import annotations

import hashlib
import itertools
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from tidal.authz import Decision, DecisionRequest
from tidal.org import DataLevel


class DecisionRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int = Field(ge=1)
    decision_id: str
    request_id: str
    operation: str
    uid: str
    resource_kind: str
    data_level: DataLevel
    result: str
    hard_deny: bool
    policy_id: str
    policy_version: str
    input_hash: str
    obligations: tuple[str, ...] = ()
    mode: str
    ts: datetime


def input_hash(req: DecisionRequest) -> str:
    canonical = req.model_dump_json(exclude={"request_id"})
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DecisionLog:
    def __init__(self) -> None:
        self._records: list[DecisionRecord] = []
        self._seq = itertools.count(1)

    def record(
        self,
        req: DecisionRequest,
        decision: Decision,
        *,
        mode: str,
        now: datetime,
        would_deny: bool = False,
    ) -> DecisionRecord:
        result = "would_deny" if would_deny else (
            "allow" if decision.allowed else "deny"
        )
        record = DecisionRecord(
            seq=next(self._seq),
            decision_id=decision.decision_id,
            request_id=req.request_id,
            operation=req.operation,
            uid=req.subject.uid,
            resource_kind=req.resource.kind,
            data_level=req.resource.data_level,
            result=result,
            hard_deny=decision.hard_deny,
            policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            input_hash=input_hash(req),
            obligations=decision.obligations,
            mode=mode,
            ts=now,
        )
        self._records.append(record)
        return record

    @property
    def records(self) -> tuple[DecisionRecord, ...]:
        return tuple(self._records)

    @property
    def would_deny_count(self) -> int:
        return sum(1 for record in self._records if record.result == "would_deny")