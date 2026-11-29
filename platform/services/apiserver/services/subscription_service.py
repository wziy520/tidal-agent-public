"""Periodic task subscriptions: CRUD, owner isolation and cron triggering.

A subscription is a durable ``workflow_id + cron + params + owner`` record.
``trigger_due`` claims each due row with a compare-and-swap update, submits a
task as the subscription owner, and advances the schedule.  Submission goes
through the regular :class:`~services.apiserver.services.task_service.TaskService`
path so quotas, policy, audit and the task state machine are reused rather
than reimplemented.

Fourteen periodic business stories (weekly reports, monthly closing, daily
data-quality patrols and compliance scans) ship as presets; creating a
subscription for one of those workflow ids inherits its cron/task type unless
explicitly overridden.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from services.apiserver.auth.jwt import Principal
from services.apiserver.schemas.tasks import TaskSubmitRequest
from services.apiserver.services.subscription_cron import (
    CronError,
    CronExpression,
    next_run,
    parse_cron,
    resolve_timezone,
)
from tidal.adapters.subscription import SubscriptionRecord, SubscriptionStore
from tidal.errors import NotFound, UpstreamError, ValidationError
from tidal.models import TaskType

LOGGER = structlog.get_logger("tidal.apiserver.subscriptions")

DEFAULT_TIMEZONE = "Asia/Shanghai"
MAX_PARAMS_BYTES = 64_000
MAX_ERROR_CHARS = 500
# Mirrors services.apiserver.schemas.tasks.WORKFLOW_ID_PATTERN so a
# subscription never accepts an id the submit boundary will reject.
WORKFLOW_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_PARAM_KEYS = frozenset(
    {
        "id",
        "owner_uid",
        "tenant_id",
        "state",
        "created_at",
        "updated_at",
        "subscription_id",
        "template",
    }
)
_UPDATABLE_FIELDS = frozenset(
    {"workflow_id", "cron", "params", "title", "task_type", "timezone", "enabled"}
)


@dataclass(frozen=True)
class PeriodicStory:
    story_id: str
    title: str
    task_type: str
    cron: str
    cadence: str
    timezone: str = DEFAULT_TIMEZONE
    default_params: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "default_params", copy.deepcopy(dict(self.default_params))
        )

    @property
    def workflow_id(self) -> str:
        return self.story_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "workflow_id": self.workflow_id,
            "title": self.title,
            "task_type": self.task_type,
            "cron": self.cron,
            "timezone": self.timezone,
            "cadence": self.cadence,
            "default_params": copy.deepcopy(dict(self.default_params)),
        }


# The 14 periodic business stories from plans/usecases/business-roles.md §4.4.
PERIODIC_STORY_PRESETS: tuple[PeriodicStory, ...] = (
    PeriodicStory(
        "US-210",
        "文档站死链与术语一致性周巡检",
        TaskType.REVIEW.value,
        "0 22 * * 0",
        "weekly",
        default_params={"rules": ["dead_link", "anchor", "term_consistency"]},
    ),
    PeriodicStory(
        "US-213",
        "多项目周报自动汇总与口径对齐",
        TaskType.DOC.value,
        "0 6 * * 1",
        "weekly",
        default_params={"doc_kind": "report"},
    ),
    PeriodicStory(
        "US-214",
        "里程碑风险扫描与预警清单",
        TaskType.REVIEW.value,
        "0 7 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-217",
        "月度管理报表勾稽与差异分析",
        TaskType.DATA.value,
        "0 2 3 * *",
        "monthly",
    ),
    PeriodicStory(
        "US-231",
        "竞品与舆情周报聚合",
        TaskType.DOC.value,
        "0 6 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-235",
        "服务质量周报与坐席辅导要点",
        TaskType.DATA.value,
        "0 7 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-238",
        "销售周会纪要与跟进项回写草稿",
        TaskType.DOC.value,
        "0 8 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-242",
        "固定资产盘点差异核对",
        TaskType.DATA.value,
        "0 3 1 * *",
        "monthly",
    ),
    PeriodicStory(
        "US-244",
        "供应商合同到期与续签提醒清单",
        TaskType.DATA.value,
        "0 9 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-246",
        "周期经营报表自动生成与异常标注",
        TaskType.DATA.value,
        "0 5 * * 1",
        "weekly",
    ),
    PeriodicStory(
        "US-247",
        "数据质量巡检与口径漂移检测",
        TaskType.DATA.value,
        "0 1 * * *",
        "daily",
    ),
    PeriodicStory(
        "US-249",
        "每日经营简报",
        TaskType.DOC.value,
        "0 23 * * *",
        "daily",
    ),
    PeriodicStory(
        "US-252",
        "跨部门 OKR 进度汇总与偏差提示",
        TaskType.DOC.value,
        "0 3 1 * *",
        "monthly",
    ),
    PeriodicStory(
        "US-254",
        "制度执行一致性扫描",
        TaskType.REVIEW.value,
        "0 4 1 * *",
        "monthly",
    ),
)
_PRESETS_BY_ID = {preset.story_id: preset for preset in PERIODIC_STORY_PRESETS}

SubmitFn = Callable[..., Awaitable[Any]]
TenantLookup = Callable[[str], Awaitable[Any]]


class SubscriptionService:
    def __init__(
        self,
        store: SubscriptionStore,
        *,
        submit: SubmitFn,
        clock: Callable[[], datetime],
        tenant_lookup: TenantLookup | None = None,
        audit: Any | None = None,
        presets: tuple[PeriodicStory, ...] = PERIODIC_STORY_PRESETS,
        max_due: int = 100,
        id_factory: Callable[[], str] | None = None,
        workflow_exists: Callable[[str], bool] | None = None,
        workflow_task_type: Callable[[str], str | None] | None = None,
    ) -> None:
        if max_due <= 0:
            raise ValueError("max_due must be positive")
        self._store = store
        self._submit = submit
        self._clock = clock
        self._tenant_lookup = tenant_lookup
        self._audit = audit
        self._presets = tuple(presets)
        self._preset_index = {preset.story_id: preset for preset in self._presets}
        self._max_due = max_due
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._workflow_exists = workflow_exists
        self._workflow_task_type = workflow_task_type
        self._trigger_lock = asyncio.Lock()

    # -- CRUD --------------------------------------------------------------
    async def create(
        self,
        *,
        principal: Principal,
        tenant_id: str,
        workflow_id: str,
        cron: str | None = None,
        params: Mapping[str, Any] | None = None,
        title: str | None = None,
        task_type: str | None = None,
        timezone: str | None = None,
        enabled: bool = True,
        request_id: str = "",
    ) -> SubscriptionRecord:
        workflow = _validate_workflow_id(workflow_id)
        self._require_known_workflow(workflow)
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean")
        await self._require_tenant(tenant_id)
        preset = self._preset_index.get(workflow)
        cron_text = cron or (preset.cron if preset else None)
        if cron_text is None:
            raise ValidationError(
                f"cron is required for workflow {workflow!r}; no periodic preset exists"
            )
        cron_expr = _validate_cron(cron_text)
        tz_name = timezone or (preset.timezone if preset else DEFAULT_TIMEZONE)
        zone = _validate_timezone(tz_name)
        declared_type = None
        if self._workflow_task_type is not None:
            try:
                declared_type = self._workflow_task_type(workflow)
            except Exception:  # noqa: BLE001 - existence check already ran
                declared_type = None
        effective_type = task_type or (
            preset.task_type if preset else declared_type or TaskType.DATA.value
        )
        kind = _validate_task_type(effective_type)
        title_text = title or (preset.title if preset else workflow)
        merged = _merge_params(preset, params, workflow)
        now = self._now()
        next_at = next_run(cron_expr, now, zone) if enabled else None
        record = SubscriptionRecord(
            id=self._id_factory(),
            tenant_id=tenant_id,
            owner_uid=principal.uid,
            workflow_id=workflow,
            title=_validate_title(title_text),
            task_type=kind,
            cron=cron_expr.source,
            timezone=zone.key,
            params=merged,
            enabled=bool(enabled),
            next_run_at=next_at,
            last_run_at=None,
            last_task_id=None,
            last_error=None,
            run_count=0,
            failure_count=0,
            created_at=now,
            updated_at=now,
        )
        await self._store.save(record)
        await self._audit_event(
            "subscription.created", record, principal.uid, request_id
        )
        return record

    async def list_subscriptions(
        self, *, principal: Principal
    ) -> list[SubscriptionRecord]:
        if principal.role == "platform-admin":
            return await self._store.list_all()
        return await self._store.list_for_owner(principal.tenant_id, principal.uid)

    async def get(
        self, *, principal: Principal, subscription_id: str
    ) -> SubscriptionRecord:
        return await self._load_owned(principal, subscription_id)

    async def update(
        self,
        *,
        principal: Principal,
        subscription_id: str,
        changes: Mapping[str, Any],
        request_id: str = "",
    ) -> SubscriptionRecord:
        record = await self._load_owned(principal, subscription_id)
        unknown = set(changes) - _UPDATABLE_FIELDS
        if unknown:
            raise ValidationError(f"unknown subscription fields: {sorted(unknown)}")
        validated = self._validate_changes(record, changes)
        now = self._now()
        schedule_changed = (
            validated.get("cron", record.cron) != record.cron
            or validated.get("timezone", record.timezone) != record.timezone
            or validated.get("enabled", record.enabled) != record.enabled
        )
        if not validated.get("enabled", record.enabled):
            next_at = None
        elif schedule_changed or record.next_run_at is None:
            next_at = next_run(
                parse_cron(validated.get("cron", record.cron)),
                now,
                resolve_timezone(validated.get("timezone", record.timezone)),
            )
        else:
            next_at = record.next_run_at
        updated = record.with_changes(
            **validated, next_run_at=next_at, updated_at=now
        )
        await self._store.save(updated)
        await self._audit_event(
            "subscription.updated", updated, principal.uid, request_id
        )
        return updated

    async def delete(
        self, *, principal: Principal, subscription_id: str, request_id: str = ""
    ) -> SubscriptionRecord:
        record = await self._load_owned(principal, subscription_id)
        if not await self._store.delete(subscription_id):
            raise NotFound("subscription not found")
        await self._audit_event(
            "subscription.deleted", record, principal.uid, request_id
        )
        return record

    # -- triggering --------------------------------------------------------
    async def trigger(
        self, *, principal: Principal, subscription_id: str, request_id: str = ""
    ) -> str:
        record = await self._load_owned(principal, subscription_id)
        now = self._now()
        slot = int(now.timestamp())
        task_id = await self._submit_record(
            record,
            request_id=request_id,
            idempotency_key=f"sub-manual-{record.id}-{slot}",
        )
        updated = record.with_changes(
            last_run_at=now,
            last_task_id=task_id,
            last_error=None,
            run_count=record.run_count + 1,
            updated_at=now,
        )
        await self._store.save(updated)
        await self._audit_event(
            "subscription.triggered", updated, principal.uid, request_id
        )
        return task_id

    async def trigger_due(
        self, *, now: datetime | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        current = self._now() if now is None else _ensure_aware(now)
        due = await self._store.list_due(
            current, limit=self._max_due if limit is None else limit
        )
        submitted: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        async with self._trigger_lock:
            for record in due:
                result = await self._fire(record, current)
                if result.get("task_id"):
                    submitted.append(
                        {
                            "subscription_id": record.id,
                            "task_id": result["task_id"],
                        }
                    )
                elif result.get("error"):
                    failed.append(
                        {
                            "subscription_id": record.id,
                            "error": result["error"],
                        }
                    )
        return {"checked": len(due), "submitted": submitted, "failed": failed}

    async def _fire(
        self, record: SubscriptionRecord, now: datetime
    ) -> dict[str, Any]:
        try:
            cron_expr = parse_cron(record.cron)
            zone = resolve_timezone(record.timezone)
            scheduled_for = record.next_run_at
            upcoming = next_run(cron_expr, now, zone)
        except CronError as exc:
            message = str(exc)
            # A stored schedule that no longer parses (corrupt row or missing
            # tzdata) would otherwise fire and fail on every tick.  Fail closed
            # by disabling it until an operator repairs the subscription.
            disabled = record.with_changes(
                enabled=False,
                next_run_at=None,
                last_error=message[:MAX_ERROR_CHARS],
                failure_count=record.failure_count + 1,
                updated_at=now,
            )
            await self._store.save(disabled)
            await self._safe_audit_event(
                "subscription.disabled_invalid_schedule",
                disabled,
                disabled.owner_uid,
            )
            return {"error": message}
        claimed = await self._store.claim(
            record.id,
            expected_next_run_at=scheduled_for,
            now=now,
            next_run_at=upcoming,
        )
        if claimed is None:
            return {}
        slot = int(scheduled_for.timestamp()) if scheduled_for else int(now.timestamp())
        try:
            task_id = await self._submit_record(
                claimed,
                request_id="subscription-cron",
                idempotency_key=f"sub-{claimed.id}-{slot}",
            )
        except Exception as exc:  # noqa: BLE001 - one failure must not stop others
            message = _error_text(exc)
            LOGGER.warning(
                "subscription_submit_failed",
                subscription_id=claimed.id,
                workflow_id=claimed.workflow_id,
                error=message,
                exc_info=True,
            )
            await self._record_failure(claimed, now, message, count_failure=True)
            return {"error": message}
        updated = claimed.with_changes(
            last_task_id=task_id, last_error=None, updated_at=now
        )
        await self._store.save(updated)
        await self._safe_audit_event(
            "subscription.triggered", updated, updated.owner_uid
        )
        return {"task_id": task_id}

    async def _record_failure(
        self,
        record: SubscriptionRecord,
        now: datetime,
        message: str,
        *,
        count_failure: bool = True,
    ) -> None:
        updated = record.with_changes(
            last_error=message[:MAX_ERROR_CHARS],
            failure_count=record.failure_count + (1 if count_failure else 0),
            updated_at=now,
        )
        await self._store.save(updated)
        await self._safe_audit_event(
            "subscription.trigger_failed", updated, updated.owner_uid
        )

    async def _submit_record(
        self, record: SubscriptionRecord, *, request_id: str, idempotency_key: str
    ) -> str:
        request = self._task_request(record)
        principal = Principal(
            uid=record.owner_uid, tenant_id=record.tenant_id, role="employee"
        )
        result = await self._submit(
            principal=principal,
            request=request,
            tenant_id=record.tenant_id,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
        task = getattr(result, "task", None)
        task_id = str(getattr(task, "id", "") or "")
        if not task_id:
            raise UpstreamError("task submitter returned no task id")
        return task_id

    @staticmethod
    def _task_request(record: SubscriptionRecord) -> TaskSubmitRequest:
        params = dict(record.params)
        params.setdefault("subscription_id", record.id)
        return TaskSubmitRequest(
            task_type=TaskType(record.task_type),
            title=record.title,
            params=params,
            workflow_id=record.workflow_id,
        )

    # -- helpers -----------------------------------------------------------
    def periodic_presets(self) -> list[dict[str, Any]]:
        return [preset.as_dict() for preset in self._presets]

    async def _load_owned(
        self, principal: Principal, subscription_id: str
    ) -> SubscriptionRecord:
        record = await self._store.get(subscription_id)
        if record is None or not _can_access(principal, record):
            raise NotFound("subscription not found")
        return record

    async def _require_tenant(self, tenant_id: str) -> None:
        if self._tenant_lookup is None:
            return
        if await self._tenant_lookup(tenant_id) is None:
            raise NotFound("tenant not found")

    def _require_known_workflow(self, workflow_id: str) -> None:
        """Reject subscriptions that would 404 on the first trigger.

        The catalogue is the single contract for executable workflows.  A
        deployment that did not mount the bundle has no executable ids; the
        API then rejects every subscription instead of accepting a record that
        can never run (fail closed).
        """

        if self._workflow_exists is None:
            return
        try:
            exists = bool(self._workflow_exists(workflow_id))
        except Exception as exc:  # noqa: BLE001 - catalogue outage is a 502
            raise UpstreamError("workflow catalogue is unavailable") from exc
        if not exists:
            raise ValidationError(f"unknown workflow: {workflow_id}")

    def _validate_changes(
        self, record: SubscriptionRecord, changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for name, value in changes.items():
            if name == "workflow_id":
                resolved = _validate_workflow_id(value)
                self._require_known_workflow(resolved)
                validated[name] = resolved
            elif name == "cron":
                validated[name] = _validate_cron(value).source
            elif name == "timezone":
                validated[name] = _validate_timezone(value).key
            elif name == "task_type":
                validated[name] = _validate_task_type(value)
            elif name == "title":
                validated[name] = _validate_title(value)
            elif name == "params":
                workflow = validated.get("workflow_id", record.workflow_id)
                validated[name] = _validate_params(value, workflow)
            elif name == "enabled":
                if not isinstance(value, bool):
                    raise ValidationError("enabled must be a boolean")
                validated[name] = value
        # Validate params against a workflow id changed in the same PATCH.
        if "workflow_id" in validated and "params" not in validated:
            _validate_params(record.params, validated["workflow_id"])
        effective = {**record.__dict__, **validated}
        _validate_cron(effective["cron"])
        _validate_timezone(effective["timezone"])
        _validate_task_type(effective["task_type"])
        _validate_title(effective["title"])
        return validated

    def _now(self) -> datetime:
        return _ensure_aware(self._clock())

    async def _audit_event(
        self, action: str, record: SubscriptionRecord, actor: str, request_id: str
    ) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            tenant_id=record.tenant_id,
            actor=actor,
            action=action,
            resource_type="subscription",
            resource_id=record.id,
            payload={
                "subscription_id": record.id,
                "workflow_id": record.workflow_id,
                "cron": record.cron,
                "enabled": record.enabled,
                "task_id": record.last_task_id,
            },
            request_id=request_id,
        )

    async def _safe_audit_event(
        self, action: str, record: SubscriptionRecord, actor: str
    ) -> None:
        try:
            await self._audit_event(action, record, actor, "subscription-cron")
        except Exception:  # noqa: BLE001 - the schedule update already happened
            LOGGER.warning(
                "subscription_audit_failed",
                action=action,
                subscription_id=record.id,
            )


class SubscriptionScheduler:
    """In-process ticker; production may also call the internal HTTP endpoint."""

    def __init__(self, service: SubscriptionService, *, interval_s: float = 30.0) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be positive")
        self._service = service
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None

    async def run_once(self) -> dict[str, Any]:
        return await self._service.trigger_due()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(
                self._loop(), name="tidal-subscription-scheduler"
            )

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval_s)
                try:
                    await self.run_once()
                except Exception:  # noqa: BLE001 - keep the ticker alive
                    LOGGER.exception("subscription_tick_failed")
        except asyncio.CancelledError:
            raise


def _can_access(principal: Principal, record: SubscriptionRecord) -> bool:
    if principal.role == "platform-admin":
        return True
    return (
        principal.uid == record.owner_uid
        and principal.tenant_id == record.tenant_id
    )


def _validate_workflow_id(value: Any) -> str:
    if not isinstance(value, str) or not WORKFLOW_ID_PATTERN.fullmatch(value.strip()):
        raise ValidationError(
            "workflow_id must be 1-64 characters of letters, digits, '.', '_' or '-'"
        )
    return value.strip()


def _validate_cron(value: Any) -> CronExpression:
    try:
        return parse_cron(value)
    except CronError as exc:
        raise ValidationError(f"invalid cron expression: {exc}") from exc


def _validate_timezone(value: Any):
    try:
        return resolve_timezone(value)
    except CronError as exc:
        raise ValidationError(f"invalid timezone: {exc}") from exc


def _validate_task_type(value: Any) -> str:
    if isinstance(value, TaskType):
        return value.value
    try:
        return TaskType(str(value)).value
    except ValueError as exc:
        raise ValidationError(f"invalid task_type {value!r}") from exc


def _validate_title(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("title must be a non-empty string")
    if len(value) > 200:
        raise ValidationError("title exceeds 200 characters")
    return value.strip()


def _validate_params(value: Any, workflow_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError("params must be an object")
    params = dict(value)
    reserved = RESERVED_PARAM_KEYS & set(params)
    if reserved:
        raise ValidationError(
            f"params must not contain server fields: {sorted(reserved)}"
        )
    embedded = params.get("workflow_id")
    if embedded not in (None, workflow_id):
        raise ValidationError("params.workflow_id must match workflow_id")
    try:
        encoded = json.dumps(params, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise ValidationError("params must be JSON serialisable") from exc
    if len(encoded.encode()) > MAX_PARAMS_BYTES:
        raise ValidationError("params exceed the size limit")
    return params


def _merge_params(
    preset: PeriodicStory | None, params: Mapping[str, Any] | None, workflow_id: str
) -> dict[str, Any]:
    if params is not None and not isinstance(params, Mapping):
        raise ValidationError("params must be an object")
    merged = dict(preset.default_params) if preset else {}
    merged.update(dict(params or {}))
    return _validate_params(merged, workflow_id)


def _ensure_aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValidationError("clock must return a timezone-aware datetime")
    return value.astimezone(UTC)


def _error_text(exc: Exception) -> str:
    message = getattr(exc, "message", "") or str(exc) or exc.__class__.__name__
    return str(message)[:MAX_ERROR_CHARS]


__all__ = [
    "PERIODIC_STORY_PRESETS",
    "PeriodicStory",
    "SubscriptionScheduler",
    "SubscriptionService",
]