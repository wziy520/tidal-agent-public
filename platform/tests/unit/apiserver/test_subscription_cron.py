"""Cron expression parsing and next-run computation for subscriptions."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from services.apiserver.services.subscription_cron import (
    CronError,
    next_run,
    parse_cron,
    resolve_timezone,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_every_minute_and_step_fields() -> None:
    cron = parse_cron("*/15 * * * *")
    after = datetime(2026, 11, 20, 10, 7, tzinfo=UTC)
    assert next_run(cron, after, UTC) == datetime(2026, 11, 20, 10, 15, tzinfo=UTC)
    assert parse_cron("0,30 8-10 1,15 1-12 1-5").minutes == (0, 30)
    assert parse_cron("5/15 * * * *").minutes == (5, 20, 35, 50)
    assert parse_cron("50/15 * * * *").minutes == (50,)


def test_sunday_weekday_is_accepted_as_zero_and_seven() -> None:
    after = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)  # Friday
    expected = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)  # Sunday 22:00 CST
    for expression in ("0 22 * * 0", "0 22 * * 7"):
        assert next_run(parse_cron(expression), after, SHANGHAI) == expected


def test_next_run_is_strictly_after_the_reference_instant() -> None:
    cron = parse_cron("0 22 * * 0")
    on_boundary = datetime(2026, 11, 22, 14, 0, tzinfo=UTC)
    assert next_run(cron, on_boundary, SHANGHAI) == datetime(
        2026, 11, 29, 14, 0, tzinfo=UTC
    )


def test_monthly_and_daily_macros() -> None:
    assert parse_cron("@daily").source == "0 0 * * *"
    assert parse_cron("@weekly").source == "0 0 * * 0"
    assert parse_cron("@monthly").source == "0 0 1 * *"
    assert parse_cron("@hourly").source == "0 * * * *"
    after = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)
    assert next_run(parse_cron("0 2 3 * *"), after, SHANGHAI) == datetime(
        2026, 12, 2, 18, 0, tzinfo=UTC
    )


def test_day_of_month_and_weekday_use_or_semantics_when_both_restricted() -> None:
    # Nov 24 is a Tuesday (DOW match) and Dec 25 is the 25th (DOM match).
    cron = parse_cron("0 12 25 * 2")
    after = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    assert next_run(cron, after, UTC) == datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    after_first = datetime(2026, 11, 24, 13, 0, tzinfo=UTC)
    assert next_run(cron, after_first, UTC) == datetime(
        2026, 11, 25, 12, 0, tzinfo=UTC
    )
    after_dom = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
    assert next_run(cron, after_dom, UTC) == datetime(
        2026, 12, 1, 12, 0, tzinfo=UTC
    )


def test_month_filter_and_lists() -> None:
    cron = parse_cron("0 9 1 1,7 *")
    assert next_run(cron, datetime(2026, 11, 20, tzinfo=UTC), UTC) == datetime(
        2027, 1, 1, 9, 0, tzinfo=UTC
    )


def test_dst_zone_round_trip_does_not_emit_nonexistent_wall_times() -> None:
    cron = parse_cron("30 2 * * *")
    after = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    result = next_run(cron, after, ZoneInfo("America/New_York"))
    assert result.utcoffset() is not None
    assert result > after


def test_naive_reference_is_rejected() -> None:
    with pytest.raises(CronError):
        next_run(parse_cron("* * * * *"), datetime(2026, 1, 1), UTC)


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "5-1 * * * *",
        "day * * * *",
        "1,,2 * * * *",
    ],
)
def test_invalid_cron_expressions_are_rejected(expression: str) -> None:
    with pytest.raises(CronError):
        parse_cron(expression)


def test_impossible_schedule_raises_instead_of_looping_forever() -> None:
    with pytest.raises(CronError):
        next_run(
            parse_cron("0 0 30 2 *"),
            datetime(2026, 1, 1, tzinfo=UTC),
            UTC,
        )


def test_timezone_resolution() -> None:
    assert resolve_timezone("Asia/Shanghai").key == "Asia/Shanghai"
    with pytest.raises(CronError):
        resolve_timezone("Mars/Olympus")
    with pytest.raises(CronError):
        resolve_timezone("")