from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from tidal.calendar import (
    CHINA_2026_HOLIDAYS,
    CHINA_2026_MAKEUP_WORKDAYS,
    DayKind,
    Override,
    TidalCalendar,
)
from tidal.errors import ValidationError

SH = ZoneInfo("Asia/Shanghai")


def at(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=SH)


def make_calendar(**overrides) -> TidalCalendar:
    params = {
        "tz": "Asia/Shanghai",
        "weekday_windows": [(time(20, 0), time(8, 0))],
        "weekend_all_day": True,
        "holidays": frozenset(),
        "workday_overrides": frozenset(),
        "override": Override.AUTO,
        "drain_lead": timedelta(minutes=15),
    }
    params.update(overrides)
    return TidalCalendar(**params)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (at("2026-11-20", "19:59"), False),  # Friday before window
        (at("2026-11-20", "20:00"), True),  # Friday window opens
        (at("2026-11-20", "21:00"), True),
        (at("2026-11-21", "07:59"), True),  # Friday's cross-midnight tail
        (at("2026-11-21", "09:00"), True),  # Saturday (weekend all day)
        (at("2026-11-22", "13:00"), True),  # Sunday
        (at("2026-11-23", "02:00"), True),  # Sunday night spills into Monday
        (at("2026-11-23", "08:00"), False),  # window closes
        (at("2026-11-23", "12:00"), False),
    ],
)
def test_is_open__default_schedule__boundaries(moment, expected):
    assert make_calendar().is_open(moment) is expected


def test_is_open__weekday_morning_spill__open():
    # Friday 07:59 belongs to Thursday 20:00-08:00.
    assert make_calendar().is_open(at("2026-11-19", "23:00")) is True
    assert make_calendar().is_open(at("2026-11-20", "07:59")) is True
    assert make_calendar().is_open(at("2026-11-20", "08:00")) is False


def test_is_open__naive_datetime__validation_error():
    with pytest.raises(ValidationError):
        make_calendar().is_open(datetime(2026, 11, 20, 21, 0))


def test_is_open__utc_input__converted_to_local():
    utc_moment = datetime(2026, 11, 20, 12, 0, tzinfo=ZoneInfo("UTC"))
    assert make_calendar().is_open(utc_moment) is True  # 20:00 Shanghai


def test_is_open__weekend_not_all_day__windows_still_apply():
    calendar = make_calendar(weekend_all_day=False)
    assert calendar.is_open(at("2026-11-21", "09:00")) is False
    assert calendar.is_open(at("2026-11-21", "20:00")) is True
    assert calendar.is_open(at("2026-11-23", "02:00")) is True


def test_is_open__no_windows__only_weekends_and_holidays_open():
    calendar = make_calendar(weekday_windows=[], holidays=frozenset({date(2026, 10, 1)}))
    assert calendar.is_open(at("2026-11-20", "21:00")) is False
    assert calendar.is_open(at("2026-11-21", "12:00")) is True
    assert calendar.is_open(at("2026-11-23", "02:00")) is False
    assert calendar.is_open(at("2026-10-01", "03:00")) is True


@pytest.mark.parametrize("clock", ["00:00", "12:00", "23:59"])
def test_is_open__holiday__open_all_day(clock):
    calendar = make_calendar(holidays=frozenset({date(2026, 10, 1)}))
    assert calendar.is_open(at("2026-10-01", clock)) is True


def test_is_open__makeup_saturday__follows_weekday_rules():
    calendar = make_calendar(workday_overrides=frozenset({date(2026, 11, 21)}))
    assert calendar.is_open(at("2026-11-21", "09:00")) is False
    assert calendar.is_open(at("2026-11-21", "20:00")) is True
    assert calendar.is_open(at("2026-11-22", "02:00")) is True  # spill into Sunday


def test_day_kind__priority_override_makeup_holiday_weekend():
    calendar = make_calendar(
        holidays=frozenset({date(2026, 10, 1), date(2026, 11, 21)}),
        workday_overrides=frozenset({date(2026, 11, 21)}),
    )
    assert calendar.day_kind(date(2026, 11, 20)) is DayKind.WEEKDAY
    assert calendar.day_kind(date(2026, 11, 21)) is DayKind.MAKEUP_WORKDAY
    assert calendar.day_kind(date(2026, 11, 22)) is DayKind.WEEKEND
    assert calendar.day_kind(date(2026, 10, 1)) is DayKind.HOLIDAY


def test_override__force_open_ignores_calendar():
    calendar = make_calendar(override=Override.FORCE_OPEN)
    assert calendar.is_open(at("2026-11-23", "12:00")) is True
    assert calendar.drain_start(at("2026-11-23", "12:00")) is None


def test_override__force_closed_ignores_calendar():
    calendar = make_calendar(override=Override.FORCE_CLOSED)
    assert calendar.is_open(at("2026-11-20", "21:00")) is False
    assert calendar.drain_start(at("2026-11-20", "21:00")) is None


def test_with_override__returns_new_object__original_unchanged():
    calendar = make_calendar()
    forced = calendar.with_override(Override.FORCE_OPEN)
    assert forced is not calendar
    assert forced.override is Override.FORCE_OPEN
    assert calendar.override is Override.AUTO
    assert calendar.is_open(at("2026-11-23", "12:00")) is False


def test_constructor__copies_inputs__immutable():
    windows = [(time(20, 0), time(8, 0))]
    holidays = {date(2026, 10, 1)}
    calendar = make_calendar(weekday_windows=windows, holidays=holidays)
    windows.append((time(1, 0), time(2, 0)))
    holidays.add(date(2026, 10, 2))
    assert calendar.weekday_windows == ((time(20, 0), time(8, 0)),)
    assert calendar.holidays == frozenset({date(2026, 10, 1)})
    with pytest.raises(AttributeError):
        calendar.override = Override.FORCE_OPEN  # type: ignore[misc]


@pytest.mark.parametrize(
    "overrides",
    [
        {"tz": "Not/AZone"},
        {"weekday_windows": [(time(20, 0), time(20, 0))]},
        {"drain_lead": timedelta(minutes=-1)},
    ],
)
def test_constructor__invalid_input__validation_error(overrides):
    with pytest.raises(ValidationError):
        make_calendar(**overrides)


def test_next_transition__friday_evening__monday_morning():
    calendar = make_calendar()
    assert calendar.next_transition(at("2026-11-20", "21:00")) == at(
        "2026-11-23", "08:00"
    )


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (at("2026-11-20", "19:00"), at("2026-11-20", "20:00")),
        (at("2026-11-23", "12:00"), at("2026-11-23", "20:00")),
        (at("2026-11-23", "07:00"), at("2026-11-23", "08:00")),
    ],
)
def test_next_transition__next_flip(moment, expected):
    assert make_calendar().next_transition(moment) == expected


@pytest.mark.parametrize(
    "moment",
    [
        at("2026-11-20", "19:00"),
        at("2026-11-20", "21:00"),
        at("2026-11-21", "03:00"),
        at("2026-11-21", "21:00"),
        at("2026-11-23", "07:00"),
        at("2026-11-23", "12:00"),
    ],
)
def test_next_transition__strictly_future_and_toggles(moment):
    calendar = make_calendar()
    bound = calendar.next_transition(moment)
    assert bound > moment
    assert calendar.is_open(bound) is not calendar.is_open(bound - timedelta(seconds=1))


def test_next_transition__weekend_not_all_day__saturday_close():
    calendar = make_calendar(weekend_all_day=False)
    assert calendar.next_transition(at("2026-11-21", "03:00")) == at(
        "2026-11-21", "08:00"
    )


def test_window_end__inside_window__returns_close():
    calendar = make_calendar()
    assert calendar.window_end(at("2026-11-20", "21:00")) == at("2026-11-23", "08:00")


def test_window_end__closed__none():
    assert make_calendar().window_end(at("2026-11-23", "12:00")) is None


def test_drain_start__inside_window__lead_before_close():
    calendar = make_calendar()
    assert calendar.drain_start(at("2026-11-20", "21:00")) == at("2026-11-23", "07:45")


def test_drain_start__morning_window__returns_same_day():
    assert make_calendar().drain_start(at("2026-11-20", "07:40")) == at(
        "2026-11-20", "07:45"
    )


def test_drain_start__closed__none():
    assert make_calendar().drain_start(at("2026-11-23", "12:00")) is None


def test_china_2026_constants__populated_and_consistent():
    assert date(2026, 1, 1) in CHINA_2026_HOLIDAYS
    assert date(2026, 10, 1) in CHINA_2026_HOLIDAYS
    assert date(2026, 10, 10) in CHINA_2026_MAKEUP_WORKDAYS
    assert not (CHINA_2026_HOLIDAYS & CHINA_2026_MAKEUP_WORKDAYS)


def test_default_2026__national_day__open_all_day():
    calendar = TidalCalendar.default_2026()
    assert calendar.is_open(at("2026-10-01", "12:00")) is True
    assert calendar.day_kind(date(2026, 10, 1)) is DayKind.HOLIDAY


def test_is_open__same_day_window__bounded():
    calendar = make_calendar(
        weekday_windows=[(time(9, 0), time(17, 0))], weekend_all_day=False
    )
    assert calendar.is_open(at("2026-11-20", "12:00")) is True
    assert calendar.is_open(at("2026-11-20", "18:00")) is False
    assert calendar.is_open(at("2026-11-20", "08:59")) is False


def test_properties__expose_immutable_config():
    calendar = make_calendar()
    assert calendar.tz == "Asia/Shanghai"
    assert calendar.weekend_all_day is True
    assert calendar.workday_overrides == frozenset()
    assert calendar.drain_lead == timedelta(minutes=15)


@pytest.mark.parametrize(
    "overrides",
    [
        {"override": "not-an-override"},
        {"weekday_windows": [("bad", time(8, 0))]},
        {"weekday_windows": [(time(20, 0),)]},
    ],
)
def test_constructor__extra_invalid_input__validation_error(overrides):
    with pytest.raises(ValidationError):
        make_calendar(**overrides)


def test_window_end__force_open__none():
    calendar = make_calendar(override=Override.FORCE_OPEN)
    assert calendar.window_end(at("2026-11-23", "12:00")) is None


def test_next_transition__force_closed__still_future_boundary():
    calendar = make_calendar(override=Override.FORCE_CLOSED)
    moment = at("2026-11-23", "12:00")
    assert calendar.next_transition(moment) > moment
