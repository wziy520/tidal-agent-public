"""Minimal five-field cron scheduling for periodic task subscriptions.

Supported syntax: ``minute hour day-of-month month day-of-week`` with ``*``,
ranges (``1-5``), lists (``1,3,5``) and steps (``*/15``, ``0-30/10``), plus the
macros ``@hourly``, ``@daily``, ``@weekly`` and ``@monthly``.  Day-of-week
uses cron numbering: ``0`` and ``7`` are Sunday.  When both day-of-month and
day-of-week are restricted, a day matches if either matches (Vixie cron
semantics).

All computation is done in an explicit ``zoneinfo`` timezone and returned in
UTC, so subscriptions stay deterministic across host timezones and DST
transitions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_SEARCH_DAYS = 366 * 5
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
# Cron weekday (0/7=Sunday) -> Python weekday (0=Monday).
_DOW_TO_PYTHON = {0: 6, 7: 6, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5}


class CronError(ValueError):
    """The cron expression or timezone cannot be scheduled."""


@dataclass(frozen=True)
class CronExpression:
    source: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_restricted: bool
    dow_restricted: bool


def parse_cron(expression: str) -> CronExpression:
    if not isinstance(expression, str):
        raise CronError("cron expression must be a string")
    source = _MACROS.get(expression.strip(), expression.strip())
    fields = source.split()
    if len(fields) != 5:
        raise CronError("cron expression must have exactly five fields")
    parsed = [
        _parse_field(text, low, high)
        for text, (low, high) in zip(fields, _FIELD_RANGES, strict=True)
    ]
    dom_restricted = _is_restricted(fields[2])
    dow_restricted = _is_restricted(fields[4])
    weekdays = frozenset(
        _DOW_TO_PYTHON[value] for value in parsed[4]
    )
    return CronExpression(
        source=source,
        minutes=tuple(sorted(parsed[0])),
        hours=tuple(sorted(parsed[1])),
        days=frozenset(parsed[2]),
        months=frozenset(parsed[3]),
        weekdays=weekdays,
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )


def resolve_timezone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name.strip():
        raise CronError("timezone is required")
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CronError(f"unknown timezone {name!r}") from exc


def next_run(
    cron: CronExpression, after: datetime, timezone: ZoneInfo
) -> datetime:
    """Return the first matching instant strictly after ``after`` (UTC)."""

    if not isinstance(after, datetime) or after.utcoffset() is None:
        raise CronError("reference time must be timezone-aware")
    local_after = after.astimezone(timezone)
    start = local_after.date()
    for offset in range(MAX_SEARCH_DAYS + 1):
        day = start + timedelta(days=offset)
        if day.month not in cron.months or not _day_matches(cron, day):
            continue
        for hour in cron.hours:
            for minute in cron.minutes:
                candidate = datetime(
                    day.year, day.month, day.day, hour, minute, tzinfo=timezone
                )
                if _nonexistent(candidate, timezone) or candidate <= local_after:
                    continue
                return candidate.astimezone(UTC)
    raise CronError("cron expression does not match within five years")


def _day_matches(cron: CronExpression, day) -> bool:  # noqa: ANN001 - date
    dom = day.day in cron.days
    dow = day.weekday() in cron.weekdays
    if cron.dom_restricted and cron.dow_restricted:
        return dom or dow
    if cron.dom_restricted:
        return dom
    if cron.dow_restricted:
        return dow
    return True


def _nonexistent(candidate: datetime, timezone: ZoneInfo) -> bool:
    round_trip = candidate.astimezone(UTC).astimezone(timezone)
    return round_trip.replace(tzinfo=None) != candidate.replace(tzinfo=None)


def _is_restricted(text: str) -> bool:
    stripped = text.strip()
    return stripped != "*" and not stripped.startswith("*/")


def _parse_field(text: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise CronError("cron field contains an empty list item")
        base, step, has_step = _split_step(part)
        start, end = _split_range(base, low, high, has_step=has_step)
        values.update(range(start, end + 1, step))
    if not values:
        raise CronError("cron field selects no values")
    return frozenset(values)


def _split_step(part: str) -> tuple[str, int, bool]:
    if "/" not in part:
        return part, 1, False
    base, raw_step = part.split("/", 1)
    if not raw_step.isdigit() or int(raw_step) <= 0:
        raise CronError("cron step must be a positive integer")
    return base, int(raw_step), True


def _split_range(
    base: str, low: int, high: int, *, has_step: bool
) -> tuple[int, int]:
    if base == "*":
        return low, high
    if "-" in base:
        first, last = base.split("-", 1)
        start, end = _number(first), _number(last)
    else:
        start = _number(base)
        # ``5/15`` means "from 5 to the field maximum every 15" (Vixie cron).
        end = high if has_step else start
    if start < low or end > high or start > end:
        raise CronError(f"cron value must be within {low}..{high}")
    return start, end


def _number(value: str) -> int:
    if not value.isdigit():
        raise CronError(f"invalid cron value {value!r}")
    return int(value)


__all__ = [
    "CronError",
    "CronExpression",
    "next_run",
    "parse_cron",
    "resolve_timezone",
]