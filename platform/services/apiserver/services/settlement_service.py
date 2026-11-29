"""Settlement orchestration: RBAC scope, state registration and audit (D-016)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.settlements import (
    SettlementPricing,
    SettlementStore,
)
from services.apiserver.schemas.settlements import SettlementEventRead
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.distribution import SettlementRecord
from tidal.errors import InvalidTransition, NotFound, ValidationError
from tidal.ports import TenantRepo

TENANT_PAGE_SIZE = 200
MAX_TENANT_PAGES = 1000
UNASSIGNED_BU = "unassigned"

ACTION_TARGETS = {
    "confirm": "confirmed",
    "settle": "settled",
    "dispute": "disputed",
}
TENANT_ADMIN = "tenant-admin"


@dataclass(frozen=True)
class ChargebackLine:
    """One BU's share of a billing period, aggregated from settlements."""

    bu: str
    tenant_count: int
    cpu_hours: float
    tokens: int
    amount: Decimal
    currency: str
    settlement_ids: tuple[str, ...]


def pricing_from(settings: APISettings) -> SettlementPricing:
    completion = settings.cost_per_1k_completion_tokens
    return SettlementPricing(
        cpu_hour=Decimal(str(settings.cost_cpu_hour)),
        per_1k_tokens=Decimal(str(settings.cost_per_1k_tokens)),
        per_1k_completion_tokens=(
            None if completion is None else Decimal(str(completion))
        ),
        currency=settings.settlement_currency,
    )


class SettlementService:
    def __init__(
        self,
        repo: SettlementStore,
        audit: AuditService,
        settings: APISettings,
        tenants: TenantRepo | None = None,
    ) -> None:
        self._repo = repo
        self._audit = audit
        self._settings = settings
        self._tenants = tenants

    async def generate(
        self,
        *,
        principal: Principal,
        tenant_id: str,
        period: str,
        request_id: str = "",
    ) -> SettlementRecord:
        if self._tenants is not None:
            tenant = await self._tenants.get(tenant_id)
            if tenant is None:
                raise NotFound("tenant not found")
        record = await self._repo.generate(tenant_id, period)
        await self._audit.append(
            tenant_id=tenant_id,
            actor=principal.uid,
            action="settlement.generated",
            resource_type="settlement",
            resource_id=record.id,
            payload=_payload(record),
            request_id=request_id,
        )
        return record

    async def generate_for_all(
        self,
        *,
        principal: Principal,
        period: str,
        request_id: str = "",
    ) -> list[SettlementRecord]:
        """Generate one settlement per tenant for a billing period."""

        if self._tenants is None:
            raise ValidationError("tenant repository is not configured")
        records: list[SettlementRecord] = []
        for tenant in await self._all_tenants():
            records.append(
                await self.generate(
                    principal=principal,
                    tenant_id=tenant.id,
                    period=period,
                    request_id=request_id,
                )
            )
        return records

    async def events(
        self,
        *,
        principal: Principal,
        record_id: str,
        tenant_id: str | None = None,
    ) -> list[SettlementEventRead]:
        record = await self._repo.get(record_id)
        if record is None or (
            tenant_id is not None and record.tenant_id != tenant_id
        ):
            raise NotFound("settlement not found")
        self._check_scope(principal, record)
        rows = await self._audit.list_for_resource(
            tenant_id=record.tenant_id,
            resource_type="settlement",
            resource_id=record.id,
        )
        events: list[SettlementEventRead] = []
        previous: str | None = None
        for row in rows:
            action = row.action.rsplit(".", 1)[-1]
            if action == "generated":
                from_state, to_state = None, "pending"
            elif action in {"confirmed", "settled", "disputed"}:
                raw_from = row.payload.get("from_state") or previous
                from_state = str(raw_from) if raw_from else None
                to_state = str(row.payload.get("to_state") or action)
            else:
                continue
            events.append(
                SettlementEventRead(
                    id=str(row.seq),
                    settlement_id=record.id,
                    from_state=from_state,  # type: ignore[arg-type]
                    to_state=to_state,  # type: ignore[arg-type]
                    actor=row.actor,
                    ts=row.ts,
                )
            )
            previous = to_state
        return events

    async def list(
        self,
        *,
        principal: Principal,
        tenant_id: str | None,
        period: str | None,
        page: int = 1,
        limit: int = 50,
    ) -> tuple[list[SettlementRecord], int]:
        bounded = min(limit, self._settings.settlement_page_max)
        rows = await self._repo.list(tenant_id, period)
        start = (page - 1) * bounded
        return rows[start : start + bounded], len(rows)

    async def chargeback(
        self,
        *,
        principal: Principal,
        period: str,
        request_id: str = "",
    ) -> tuple[ChargebackLine, ...]:
        """Roll the period's settlement records up by BU (D10 chargeback).

        Records are generated idempotently per tenant; a BU is the tenant's
        ``bu`` attribute, falling back to its org unit, then ``unassigned``.
        """

        if self._tenants is None:
            raise ValidationError("tenant repository is not configured")
        grouped: dict[str, list[SettlementRecord]] = {}
        for tenant in await self._all_tenants():
            record = await self._repo.generate(tenant.id, period)
            key = (tenant.bu or tenant.org_unit_id or UNASSIGNED_BU).strip()
            grouped.setdefault(key or UNASSIGNED_BU, []).append(record)
        lines = tuple(
            ChargebackLine(
                bu=bu,
                tenant_count=len(records),
                cpu_hours=sum(record.cpu_hours for record in records),
                tokens=sum(record.tokens for record in records),
                amount=sum(
                    (record.amount for record in records), start=Decimal("0")
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                currency=records[0].currency,
                settlement_ids=tuple(record.id for record in records),
            )
            for bu, records in sorted(grouped.items())
        )
        await self._audit.append(
            tenant_id=None,
            actor=principal.uid,
            action="settlement.chargeback_generated",
            resource_type="settlement_chargeback",
            resource_id=period,
            payload={
                "period": period,
                "bu_count": len(lines),
                "tenant_count": sum(line.tenant_count for line in lines),
                "total_amount": str(
                    sum((line.amount for line in lines), start=Decimal("0")).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                ),
                "currency": self._settings.settlement_currency,
            },
            request_id=request_id,
        )
        return lines

    async def _all_tenants(self) -> list[Any]:
        if self._tenants is None:
            return []
        tenants: list[Any] = []
        page = 1
        while page <= MAX_TENANT_PAGES:
            rows, total = await self._tenants.list(page, TENANT_PAGE_SIZE)
            tenants.extend(rows)
            if not rows or page * TENANT_PAGE_SIZE >= total:
                break
            page += 1
        return tenants

    async def transition(
        self,
        *,
        principal: Principal,
        record_id: str,
        action: str,
        request_id: str = "",
    ) -> SettlementRecord:
        record = await self._repo.get(record_id)
        if record is None:
            raise NotFound("settlement not found")
        self._check_scope(principal, record)
        target = ACTION_TARGETS[action]
        try:
            updated = await self._repo.transition(record_id, target, principal.uid)
        except InvalidTransition:
            await self._audit_rejected(principal, record, target, request_id)
            raise
        await self._audit.append(
            tenant_id=record.tenant_id,
            actor=principal.uid,
            action=f"settlement.{target}",
            resource_type="settlement",
            resource_id=record.id,
            payload={
                **_payload(updated),
                "from_state": record.state,
                "to_state": target,
            },
            request_id=request_id,
        )
        return updated

    @staticmethod
    def _check_scope(principal: Principal, record: SettlementRecord) -> None:
        if principal.role == TENANT_ADMIN and record.tenant_id != principal.tenant_id:
            raise NotFound("settlement not found")

    async def _audit_rejected(
        self,
        principal: Principal,
        record: SettlementRecord,
        target: str,
        request_id: str,
    ) -> None:
        await self._audit.append(
            tenant_id=record.tenant_id,
            actor=principal.uid,
            action="settlement.transition_rejected",
            resource_type="settlement",
            resource_id=record.id,
            payload={
                "from_state": record.state,
                "to_state": target,
                "period": record.period,
            },
            request_id=request_id,
        )


def _payload(record: SettlementRecord) -> dict[str, object]:
    return {
        "settlement_id": record.id,
        "tenant_id": record.tenant_id,
        "period": record.period,
        "cpu_hours": record.cpu_hours,
        "tokens": record.tokens,
        "task_count": record.task_count,
        "amount": str(record.amount),
        "currency": record.currency,
        "state": record.state,
    }