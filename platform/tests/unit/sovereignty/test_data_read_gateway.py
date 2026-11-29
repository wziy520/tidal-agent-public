"""E2 PEP-4: data read gateway denies, masks, redacts and audits fail-closed."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from services.apiserver.data_read_gateway import (
    DataReadAuditError,
    DataReadGateway,
    DataReadPolicy,
    DataReadRequest,
    ReadOperation,
)
from tidal.sovereignty import DataLevel


@dataclass(frozen=True)
class Subject:
    uid: str = "u-1"
    bu: str = "bu-auto"
    clearance: DataLevel = DataLevel.L4
    projects: frozenset[str] = frozenset({"p-battery"})
    status: str = "active"
    zone: str = "Z3"


class AuditSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.events: list[dict] = []

    async def append(self, event: dict) -> None:
        if self.fail:
            raise RuntimeError("audit sink unavailable")
        self.events.append(event)


ROWS = (
    {"id": "1", "code": "x", "email": "a@corp.internal"},
    {"id": "2", "code": "y", "email": "b@corp.internal"},
)


def request(**overrides) -> DataReadRequest:
    values = {
        "tenant_id": "tenant-1",
        "level": DataLevel.L2,
        "owner_bu": "bu-auto",
        "project": "p-battery",
        "requested_prefix": "tenants/tenant-1/code",
        "columns": ("id", "code", "email"),
        "rows": ROWS,
        "max_rows": 100,
    }
    values.update(overrides)
    return DataReadRequest(**values)


def gateway(sink: AuditSink | None = None, **policy_overrides) -> DataReadGateway:
    return DataReadGateway(
        DataReadPolicy(**policy_overrides),
        audit_sink=sink or AuditSink(),
    )


async def test_allowed_read_is_audited_before_return() -> None:
    sink = AuditSink()
    result = await gateway(sink).read(Subject(), request())
    assert result.allowed is True
    assert len(result.rows) == 2
    assert sink.events and sink.events[-1]["decision"] == "allow"
    assert sink.events[-1]["action"] == "data.read"


async def test_low_clearance_gets_empty_result_and_deny_audit() -> None:
    sink = AuditSink()
    result = await gateway(sink).read(
        Subject(clearance=DataLevel.L2), request(level=DataLevel.L3)
    )
    assert result.allowed is False
    assert result.rows == ()
    assert result.reason == "clearance_insufficient"
    assert sink.events[-1]["decision"] == "deny"


async def test_inactive_subject_denied() -> None:
    result = await gateway().read(Subject(status="terminated"), request())
    assert result.allowed is False
    assert result.reason == "subject_inactive"


async def test_cross_bu_without_project_grant_denied() -> None:
    result = await gateway().read(
        Subject(bu="bu-other", projects=frozenset()), request(level=DataLevel.L2)
    )
    assert result.allowed is False
    assert result.reason == "cross_bu_denied"


async def test_cross_bu_with_project_grant_allowed() -> None:
    result = await gateway().read(
        Subject(bu="bu-other", projects=frozenset({"p-battery"})), request()
    )
    assert result.allowed is True


async def test_prefix_traversal_denied() -> None:
    result = await gateway().read(
        Subject(), request(requested_prefix="tenants/tenant-1/../tenant-2/code")
    )
    assert result.allowed is False
    assert result.reason == "prefix_denied"

    escaped = await gateway().read(
        Subject(), request(requested_prefix="tenants/tenant-2/code")
    )
    assert escaped.allowed is False
    assert escaped.reason == "prefix_denied"


async def test_pii_columns_masked_at_l2_and_above() -> None:
    result = await gateway().read(Subject(clearance=DataLevel.L3), request(level=DataLevel.L3))
    assert result.allowed is True
    assert "email" in result.masked_columns
    assert all(row["email"] == "***" for row in result.rows)
    assert result.rows[0]["code"] == "x"


async def test_export_of_secure_data_forbidden() -> None:
    result = await gateway().read(
        Subject(), request(level=DataLevel.L4, operation=ReadOperation.EXPORT)
    )
    assert result.allowed is False
    assert result.reason == "export_denied"


async def test_export_of_l3_requires_approval() -> None:
    denied = await gateway().read(
        Subject(), request(level=DataLevel.L3, operation=ReadOperation.EXPORT)
    )
    assert denied.allowed is False
    assert denied.reason == "approval_required"

    allowed = await gateway().read(
        Subject(),
        request(
            level=DataLevel.L3,
            operation=ReadOperation.EXPORT,
            approval_id="apr-1",
        ),
    )
    assert allowed.allowed is True


async def test_row_limit_truncates_but_is_visible() -> None:
    result = await gateway().read(Subject(), request(max_rows=1))
    assert result.allowed is True
    assert len(result.rows) == 1
    assert result.truncated is True


async def test_audit_failure_blocks_allowed_read() -> None:
    sink = AuditSink(fail=True)
    with pytest.raises(DataReadAuditError):
        await gateway(sink).read(Subject(), request())