"""Регрессии разбора времени сброса и устаревших форм HTTP-date."""

from datetime import datetime, timezone

import pytest

from core.quarantine_machine.config import QuarantineConfig
from core.quarantine_outcome import parse_retry_after_seconds
from core.quota_reset_date import parse_date_reset_seconds, parse_http_date_retry_after

_JAN_1 = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
_DEC_30 = datetime(2026, 12, 30, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize(
    "tail",
    [
        " 05:00 pmm",
        " 05:00 amx",
        " 05:00 pm:xx",
        " 05:00 am:30",
        " 05:00PMM",
        " 5pmm",
        " 5pmmm",
        " 5am:30",
        " 5amount",
        " 5 amx",
        " 5 PMxx",
        " 5 pm2",
        " 05:00 am_",
        " 00:30 am",
        " 13:00 PM",
        " 05:00x",
        " 05:xx",
        ", at 05:xx",
        ",at 05:xx",
        ", at ",
        ":30",
    ],
)
def test_invalid_time_has_no_fallback(tail: str) -> None:
    assert parse_date_reset_seconds("resets Jan 2" + tail, _JAN_1, cooldown_max_s=604800) == []


@pytest.mark.parametrize(
    ("tail", "seconds"),
    [
        (" 05:00", 104400.0),
        (" 05:00 pm", 147600.0),
        (" 5pm", 147600.0),
        (",at 5pm", 147600.0),
        (",5pm", 147600.0),
        (",05:00", 104400.0),
        (" 05:00 amount remaining: 0", 104400.0),
        (" 05:00 among others", 104400.0),
        (" 05:00 please wait", 104400.0),
        (" 05:00 pm. retry", 147600.0),
        (",\tat\t05:00\tPm", 147600.0),
        (" 5:30", 106200.0),
        (", 6pm (Europe/Moscow)", 140400.0),
    ],
)
def test_explicit_clock(tail: str, seconds: float) -> None:
    assert parse_date_reset_seconds("resets Jan 2" + tail, _JAN_1, cooldown_max_s=604800) == [seconds]


@pytest.mark.parametrize(
    "text",
    [
        "Quota resets Jan 2: please upgrade",
        "Quota resets Jan 2 : retry later",
        "Limit resets Jan 2\n429 Too Many Requests",
        "Limit resets Jan 2, 100 requests left",
        "Limit resets Jan 2\n05:00 retry",
    ],
)
def test_date_only_uses_end_of_day(text: str) -> None:
    assert parse_date_reset_seconds(text, _JAN_1, cooldown_max_s=604800) == [172800.0]


def test_asctime_utc_and_quarantine_limit() -> None:
    raw = "Wed Dec 30 00:02:00 2026"
    cfg = QuarantineConfig(QUOTA_RESET_MIN_SECONDS=10, QUOTA_RESET_MAX_SECONDS=90)
    assert parse_http_date_retry_after(raw, _DEC_30) == 120.0
    assert parse_retry_after_seconds({"Retry-After": raw}, cfg, now_s=_DEC_30) == 90.0
    assert parse_http_date_retry_after("Sat Jan  2 00:00:00 2027", _JAN_1) == 86400.0


@pytest.mark.parametrize(
    "raw",
    [
        "Thu Dec 30 00:02:00 2026",
        "Wed Dec 32 00:02:00 2026",
        "Wed Dec 30 00:02:00 2026 GMT",
        "Sat Jan 2 00:00:00 2027",
        "Wed Dec 30 24:00:00 2026",
    ],
)
def test_invalid_asctime(raw: str) -> None:
    assert parse_http_date_retry_after(raw, _DEC_30) is None


def test_rfc850_selects_century_before_weekday_check() -> None:
    now = datetime(2044, 1, 1, tzinfo=timezone.utc).timestamp()
    assert parse_http_date_retry_after("Sunday, 06-Nov-94 08:49:37 GMT", now) == 0.0
    assert parse_http_date_retry_after("Saturday, 06-Nov-94 08:49:37 GMT", now) is None


def test_rfc850_selects_century_before_validating_leap_day() -> None:
    now = datetime(2050, 1, 1, tzinfo=timezone.utc).timestamp()
    assert parse_http_date_retry_after("Tuesday, 29-Feb-00 00:00:00 GMT", now) == 0.0
    assert parse_http_date_retry_after("Monday, 29-Feb-00 00:00:00 GMT", now) is None


@pytest.mark.parametrize(
    ("raw", "wrong_weekday"),
    [
        ("Sat, 31 Dec 2016 23:59:60 GMT", "Sun, 31 Dec 2016 23:59:60 GMT"),
        ("Saturday, 31-Dec-16 23:59:60 GMT", "Sunday, 31-Dec-16 23:59:60 GMT"),
        ("Sat Dec 31 23:59:60 2016", "Sun Dec 31 23:59:60 2016"),
    ],
)
def test_http_date_leap_second(raw: str, wrong_weekday: str) -> None:
    midnight = datetime(2017, 1, 1, tzinfo=timezone.utc).timestamp()
    assert parse_http_date_retry_after(raw, midnight + 60) == 0.0
    assert parse_http_date_retry_after(raw, midnight - 1) == 1.0
    assert parse_http_date_retry_after(raw.replace(":60", ":61"), midnight) is None
    assert parse_http_date_retry_after(wrong_weekday, midnight) is None


@pytest.mark.parametrize(
    ("month", "day", "at_threshold", "one_second_later"),
    [
        (11, 6, "Saturday, 06-Nov-94 08:49:37 GMT", "Sunday, 06-Nov-94 08:49:38 GMT"),
        (2, 29, "Sunday, 28-Feb-94 08:49:37 GMT", "Monday, 28-Feb-94 08:49:38 GMT"),
    ],
)
def test_rfc850_utc_boundary(month: int, day: int, at_threshold: str, one_second_later: str) -> None:
    now = datetime(2044, month, day, 8, 49, 37, tzinfo=timezone.utc).timestamp()
    assert parse_http_date_retry_after(at_threshold, now) == 1577836800.0
    assert parse_http_date_retry_after(one_second_later, now) == 0.0
