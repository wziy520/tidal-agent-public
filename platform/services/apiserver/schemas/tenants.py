"""Tenant request/response schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from tidal.models import TenantQuota


class TenantQuotaIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent: int = Field(default=20, ge=1, le=200)
    daily_cpu_hours: float = Field(default=200.0, gt=0, le=100000)
    daily_tokens: int = Field(default=20_000_000, ge=0, le=10**12)
    weight: float = Field(default=1.0, gt=0, le=100)
    storage_gb: float = Field(default=0.0, ge=0.0)
    mcp_calls_per_day: int = Field(default=0, ge=0)
    egress_gb: float = Field(default=0.0, ge=0.0)

    def to_quota(self) -> TenantQuota:
        return TenantQuota(
            max_concurrent=self.max_concurrent,
            daily_cpu_hours=self.daily_cpu_hours,
            daily_tokens=self.daily_tokens,
            weight=self.weight,
            storage_gb=self.storage_gb,
            mcp_calls_per_day=self.mcp_calls_per_day,
            egress_gb=self.egress_gb,
        )


class TenantQuotaPatch(BaseModel):
    """Partial quota update; omitted fields keep their current values."""

    model_config = ConfigDict(extra="forbid")

    max_concurrent: int | None = Field(default=None, ge=1, le=200)
    daily_cpu_hours: float | None = Field(default=None, gt=0, le=100000)
    daily_tokens: int | None = Field(default=None, ge=0, le=10**12)
    weight: float | None = Field(default=None, gt=0, le=100)
    storage_gb: float | None = Field(default=None, ge=0.0)
    mcp_calls_per_day: int | None = Field(default=None, ge=0)
    egress_gb: float | None = Field(default=None, ge=0.0)


class TenantCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_uid: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    kind: Literal["employee", "team", "org_unit"] = "employee"
    quota: TenantQuotaIn = Field(default_factory=TenantQuotaIn)
    # E1 additive governance binding: an ``org_unit`` tenant may be created
    # directly with its directory unit and BU attributes (D5).
    org_unit_id: str | None = Field(default=None, max_length=128)
    bu: str | None = Field(default=None, max_length=128)
    data_domain: str | None = Field(default=None, max_length=128)
    sovereignty_profile: str | None = Field(default=None, max_length=64)


class TenantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    status: Literal["active", "suspended"] | None = None
    quota: TenantQuotaIn | None = None


class TenantRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    owner_uid: str
    display_name: str
    kind: str
    namespace: str
    quota: TenantQuota
    status: str
    created_at: datetime
    org_unit_id: str | None = None
    bu: str | None = None
    data_domain: str | None = None
    sovereignty_profile: str | None = None


def tenant_to_read(tenant, status: str) -> TenantRead:
    return TenantRead(
        id=tenant.id,
        owner_uid=tenant.owner_uid,
        display_name=tenant.display_name,
        kind=tenant.kind,
        namespace=tenant.namespace,
        quota=tenant.quota,
        status=status,
        created_at=tenant.created_at,
        org_unit_id=tenant.org_unit_id,
        bu=tenant.bu,
        data_domain=tenant.data_domain,
        sovereignty_profile=tenant.sovereignty_profile,
    )