"""Tidal window calendar: cross-midnight windows, holidays and make-up days.

The calendar is an immutable configuration object.  All times are interpreted
in ``tz``; callers must pass timezone-aware datetimes.  Day-kind precedence is
``make-up workday > holiday > weekend > weekday``; a manual override bypasses
calendar rules entirely (``headroom`` gating still applies elsewhere).

China 2026 constants are provisional and must be refreshed when the State
Council publishes the official schedule.  They are intentionally kept as
module constants so hot-reloading a new table is a pure object swap.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tidal.errors import ValidationError

logger = logging.getLogger(__name__)

WEEKEND_START = 5  # datetime.weekday(): Saturday=5, Sunday=6
SEARCH_DAYS_BEFORE = 1
SEARCH_DAYS_AFTER = 8
BOUNDARY_EPSILON = timedelta(seconds=1)

# Must match TidalSettings.weekday_window default (D-014: 18:00-08:00); a
# 20:00 default made in-memory/local runs open two hours later than production.
_DEFAULT_WINDOW_START = time(18, 0)
_DEFAULT_WINDOW_END = time(8, 0)
_DEFAULT_DRAIN_LEAD = timedelta(minutes=15)

# Provisional 2026 schedule (国务院办公厅节假日安排).  Replace on official update.
CHINA_2026_HOLIDAYS: frozenset[date] = frozenset(
    [
        *[date(2026, 1, d) for d in (1, 2, 3)],
        *[date(2026, 2, d) for d in range(16, 23)],
        *[date(2026, 4, d) for d in (4, 5, 6)],
        *[date(2026, 5, d) for d in range(1, 6)],
        *[date(2026, 6, d) for d in (19, 20, 21)],
        *[date(2026, 9, d) for d in (25, 26, 27)],
        *[date(2026, 10, d) for d in range(1, 8)],
    ]
)

CHINA_2026_MAKEUP_WORKDAYS: frozenset[date] = frozenset(
    [
        date(2026, 1, 4),
        date(2026, 2, 14),
        date(2026, 2, 28),
        date(2026, 5, 9),
        date(2026, 10, 10),
    ]
)


class Override(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    AUTO = "auto"
    FORCE_OPEN = "force_open"
    FORCE_CLOSED = "force_closed"


class DayKind(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    WEEKDAY = "weekday"
    WEEKEND = "weekend"
    HOLIDAY = "holiday"
    MAKEUP_WORKDAY = "makeup_workday"


def _ensure_aware(dt: datetime) -> None:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValidationError("datetime must be timezone-aware")


class TidalCalendar:
    """Immutable tidal window rules; construct a new object to change them."""

    __slots__ = (
        "_tz",
        "_zone",
        "_weekday_windows",
        "_weekend_all_day",
        "_holidays",
        "_workday_overrides",
        "_override",
        "_drain_lead",
    )

    def __init__(
        self,
        tz: str,
        weekday_windows: list[tuple[time, time]],
        weekend_all_day: bool,
        holidays: frozenset[date],
        workday_overrides: frozenset[date],
        override: Override,
        drain_lead: timedelta,
    ) -> None:
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValidationError(f"invalid timezone: {tz!r}") from exc
        if drain_lead < timedelta(0):
            raise ValidationError("drain_lead must be >= 0")
        windows = self._normalise_windows(weekday_windows)
        holiday_set = frozenset(holidays)
        makeup_set = frozenset(workday_overrides)
        overlap = holiday_set & makeup_set
        if overlap:
            logger.warning(
                "holiday/makeup overlap resolved in favour of makeup workdays: %s",
                sorted(overlap),
            )
        try:
            parsed_override = Override(override)
        except ValueError as exc:
            raise ValidationError(f"invalid override: {override!r}") from exc
        self._tz = tz
        self._zone = zone
        self._weekday_windows = windows
        self._weekend_all_day = bool(weekend_all_day)
        self._holidays = holiday_set
        self._workday_overrides = makeup_set
        self._override = parsed_override
        self._drain_lead = drain_lead

    @staticmethod
    def _normalise_windows(
        windows: list[tuple[time, time]],
    ) -> tuple[tuple[time, time], ...]:
        normalised: list[tuple[time, time]] = []
        for window in windows:
            try:
                start, end = window
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"invalid window: {window!r}") from exc
            if not isinstance(start, time) or not isinstance(end, time):
                raise ValidationError(f"invalid window: {window!r}")
            if start == end:
                raise ValidationError(f"window start equals end: {window!r}")
            normalised.append((start, end))
        return tuple(normalised)

    # -- read-only configuration -------------------------------------------
    @property
    def tz(self) -> str:
        return self._tz

    @property
    def weekday_windows(self) -> tuple[tuple[time, time], ...]:
        return self._weekday_windows

    @property
    def weekend_all_day(self) -> bool:
        return self._weekend_all_day

    @property
    def holidays(self) -> frozenset[date]:
        return self._holidays

    @property
    def workday_overrides(self) -> frozenset[date]:
        return self._workday_overrides

    @property
    def override(self) -> Override:
        return self._override

    @property
    def drain_lead(self) -> timedelta:
        return self._drain_lead

    # -- calendar rules -----------------------------------------------------
    def day_kind(self, d: date) -> DayKind:
        if d in self._workday_overrides:
            return DayKind.MAKEUP_WORKDAY
        if d in self._holidays:
            return DayKind.HOLIDAY
        if d.weekday() >= WEEKEND_START:
            return DayKind.WEEKEND
        return DayKind.WEEKDAY

    def _is_all_day_open(self, kind: DayKind) -> bool:
        return kind is DayKind.HOLIDAY or (kind is DayKind.WEEKEND and self._weekend_all_day)

    def _is_window_day(self, kind: DayKind) -> bool:
        return kind in (DayKind.WEEKDAY, DayKind.MAKEUP_WORKDAY) or (
            kind is DayKind.WEEKEND and not self._weekend_all_day
        )

    def _previous_evening_open(self, d: date) -> bool:
        kind = self.day_kind(d)
        if self._is_all_day_open(kind):
            return True
        return self._is_window_day(kind) and bool(self._weekday_windows)

    def is_open(self, dt: datetime) -> bool:
        _ensure_aware(dt)
        local = dt.astimezone(self._zone)
        d, clock = local.date(), local.time()
        if self._override is Override.FORCE_OPEN:
            return True
        if self._override is Override.FORCE_CLOSED:
            return False
        kind = self.day_kind(d)
        if self._is_all_day_open(kind):
            return True
        for start, end in self._weekday_windows:
            if start < end:
                if self._is_window_day(kind) and start <= clock < end:
                    return True
            else:
                if clock >= start and self._is_window_day(kind):
                    return True
                if clock < end and self._previous_evening_open(d - timedelta(days=1)):
                    return True
        return False

    # -- boundary mathematics ----------------------------------------------
    def _day_start(self, d: date) -> datetime:
        return datetime.combine(d, time.min, tzinfo=self._zone)

    def _at(self, d: date, clock: time) -> datetime:
        return datetime.combine(d, clock, tzinfo=self._zone)

    def _boundaries(self, around: date) -> list[datetime]:
        candidates: set[datetime] = set()
        for offset in range(-SEARCH_DAYS_BEFORE, SEARCH_DAYS_AFTER + 1):
            d = around + timedelta(days=offset)
            candidates.add(self._day_start(d))
            for start, end in self._weekday_windows:
                candidates.add(self._at(d, start))
                end_day = d if end > start else d + timedelta(days=1)
                candidates.add(self._at(end_day, end))
        return sorted(candidates)

    def _next_flip(self, dt: datetime) -> datetime | None:
        local = dt.astimezone(self._zone)
        candidates = [b for b in self._boundaries(local.date()) if b > local]
        if not candidates:
            return None
        for boundary in candidates:
            if self.is_open(boundary) is not self.is_open(
                boundary - BOUNDARY_EPSILON
            ):
                return boundary
        return candidates[-1]

    def next_transition(self, dt: datetime) -> datetime:
        _ensure_aware(dt)
        if self._override is not Override.AUTO:
            # P3-1: a forced state never flips, so there is no meaningful next
            # boundary.  Return an explicit far-future sentinel instead of an
            # arbitrary boundary eight days out.
            return datetime.max.replace(tzinfo=UTC)
        boundary = self._next_flip(dt)
        if boundary is None:  # pragma: no cover - boundaries always extend 8 days
            raise ValidationError("no future transition boundary found")
        return boundary

    def window_end(self, dt: datetime) -> datetime | None:
        _ensure_aware(dt)
        local = dt.astimezone(self._zone)
        if not self.is_open(local):
            return None
        for boundary in self._boundaries(local.date()):
            if boundary <= local:
                continue
            if self.is_open(boundary) is False and self.is_open(
                boundary - BOUNDARY_EPSILON
            ):
                return boundary
        return None

    def drain_start(self, dt: datetime) -> datetime | None:
        _ensure_aware(dt)
        local = dt.astimezone(self._zone)
        if not self.is_open(local):
            return None
        end = self.window_end(local)
        if end is None:
            return None
        return end - self._drain_lead

    # -- constructors -------------------------------------------------------
    def with_override(self, override: Override) -> TidalCalendar:
        return TidalCalendar(
            tz=self._tz,
            weekday_windows=list(self._weekday_windows),
            weekend_all_day=self._weekend_all_day,
            holidays=self._holidays,
            workday_overrides=self._workday_overrides,
            override=override,
            drain_lead=self._drain_lead,
        )

    @classmethod
    def default_2026(
        cls,
        *,
        tz: str = "Asia/Shanghai",
        override: Override = Override.AUTO,
        drain_lead: timedelta = _DEFAULT_DRAIN_LEAD,
    ) -> TidalCalendar:
        return cls(
            tz=tz,
            weekday_windows=[(_DEFAULT_WINDOW_START, _DEFAULT_WINDOW_END)],
            weekend_all_day=True,
            holidays=CHINA_2026_HOLIDAYS,
            workday_overrides=CHINA_2026_MAKEUP_WORKDAYS,
            override=override,
            drain_lead=drain_lead,
        )