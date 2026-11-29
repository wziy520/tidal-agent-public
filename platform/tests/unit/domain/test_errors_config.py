from __future__ import annotations

from datetime import time, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tidal.config import TidalSettings
from tidal.errors import (
    AuthError,
    Conflict,
    ForbiddenError,
    InvalidTransition,
    NotFound,
    PreemptedError,
    QuotaExceeded,
    TidalError,
    UpstreamError,
    ValidationError,
    WindowClosed,
)
from tidal.statemachine import TaskState


@pytest.mark.parametrize(
    ("error_cls", "http_status"),
    [
        (ValidationError, 400),
        (AuthError, 401),
        (ForbiddenError, 403),
        (NotFound, 404),
        (Conflict, 409),
        (InvalidTransition, 409),
        (WindowClosed, 409),
        (QuotaExceeded, 429),
        (UpstreamError, 502),
        (PreemptedError, 409),
    ],
)
def test_error__http_status_and_code__contract(error_cls, http_status):
    assert issubclass(error_cls, TidalError)
    assert error_cls.http_status == http_status
    assert error_cls.code
    err = error_cls("boom")
    assert err.http_status == http_status
    assert err.code == error_cls.code
    assert "boom" in str(err)


def test_error__invalid_transition__carries_states():
    err = InvalidTransition(TaskState.DRAFT, TaskState.RUNNING)
    assert err.current is TaskState.DRAFT
    assert err.target is TaskState.RUNNING
    assert "DRAFT" in str(err)
    assert "RUNNING" in str(err)


def test_error__base_class__generic_status():
    err = TidalError("oops")
    assert err.http_status == 500
    assert err.code == "tidal_error"
    assert str(err) == "tidal_error: oops"


def test_settings__defaults__contract():
    settings = TidalSettings()
    assert settings.schedule_interval_s == 5
    assert settings.batch_max == 500
    assert settings.watchdog_interval_s == 30
    assert settings.theta_start == 0.25
    assert settings.theta_stop == 0.15
    assert settings.tp8_theta_start == 0.35
    assert settings.stop_streak == 2
    assert settings.drain_lead_min == 15
    assert settings.density_cap_per_node == 96
    assert settings.tz == "Asia/Shanghai"
    assert settings.weekday_window == "18:00-08:00"
    assert settings.watermark_trigger is True
    assert settings.watermark_low == 0.30
    assert settings.watermark_streak == 4
    assert settings.watermark_close_streak == 2
    assert settings.node_cpu == 256
    assert settings.node_mem_gb == 2048
    assert settings.node_ssd_gb == 16384
    assert settings.object_store_tenant_prefix == "tenants"
    assert settings.harbor_registry
    assert settings.oauth2_issuer
    assert settings.oauth2_client_id
    assert settings.oauth2_introspection_url
    assert settings.oauth2_userinfo_url
    assert settings.job_ttl_s == 3600
    assert settings.max_attempts == 3


def test_settings__frozen__assignment_rejected():
    settings = TidalSettings()
    with pytest.raises(PydanticValidationError):
        settings.batch_max = 1  # type: ignore[misc]


def test_settings__env_override__takes_effect(monkeypatch):
    monkeypatch.setenv("TIDAL_BATCH_MAX", "7")
    monkeypatch.setenv("TIDAL_THETA_START", "0.5")
    settings = TidalSettings()
    assert settings.batch_max == 7
    assert settings.theta_start == 0.5


def test_settings__secrets_absent_from_repr():
    settings = TidalSettings(
        dev_auth_secret="super-secret-value",
        pg_dsn="postgresql+asyncpg://user:pg-password@h/db",
        redis_url="redis://:redis-password@h/0",
    )
    shown = repr(settings)
    assert "super-secret-value" not in shown
    assert "pg-password" not in shown
    assert "redis-password" not in shown


@pytest.mark.parametrize(
    "overrides",
    [
        {"theta_stop": 0.4},
        {"theta_start": 1.1},
        {"batch_max": 0},
        {"density_cap_per_node": 0},
        {"drain_lead_min": -1},
        {"stop_streak": 0},
        {"watermark_low": 0.0},
        {"watermark_low": 1.0},
        {"watermark_streak": 0},
        {"node_cpu": 0},
        {"tz": "Not/AZone"},
    ],
)
def test_settings__invalid_values__fail_fast(overrides):
    with pytest.raises(PydanticValidationError):
        TidalSettings(**overrides)


def test_settings__parse_weekday_window__cross_midnight():
    settings = TidalSettings()
    assert settings.parse_weekday_window() == [(time(18, 0), time(8, 0))]


def test_settings__parse_weekday_window__multiple():
    settings = TidalSettings(weekday_window="20:00-23:00,01:00-08:00")
    assert settings.parse_weekday_window() == [
        (time(20, 0), time(23, 0)),
        (time(1, 0), time(8, 0)),
    ]


def test_settings__parse_weekday_window__invalid():
    # P3-5: construction surfaces a normal pydantic ValidationError; the
    # public parser still raises the domain error.
    with pytest.raises(PydanticValidationError):
        TidalSettings(weekday_window="20:00")
    with pytest.raises(PydanticValidationError):
        TidalSettings(weekday_window="20:00-20:00")
    with pytest.raises(ValidationError):
        TidalSettings.model_construct(
            weekday_window="20:00"
        ).parse_weekday_window()


def test_settings__drain_lead__timedelta_property():
    assert TidalSettings().drain_lead == timedelta(minutes=15)


def test_settings__tp8_threshold_order__fail_fast():
    with pytest.raises(PydanticValidationError):
        TidalSettings(tp8_theta_start=0.2, tp8_theta_stop=0.3)


def test_settings__empty_weekday_window__empty_list():
    assert TidalSettings(weekday_window="   ").parse_weekday_window() == []


def test_settings__invalid_time_value__validation_error():
    with pytest.raises(PydanticValidationError):
        TidalSettings(weekday_window="25:00-26:00")
    with pytest.raises(ValidationError):
        TidalSettings.model_construct(
            weekday_window="25:00-26:00"
        ).parse_weekday_window()


def test_error__code_override():
    err = TidalError("boom", code="custom_code")
    assert err.code == "custom_code"
    assert err.http_status == 500
