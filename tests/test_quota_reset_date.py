"""Тесты разбора текстовых дат сброса квоты и интеграции с classify_429."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.quota_classifier import QuotaRules, classify_429
from core.quota_reset_date import parse_date_reset_seconds


def _ts(iso_utc: str) -> float:
    """Переводит ISO-8601 UTC строку (с суффиксом Z) в Unix-timestamp."""
    return datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def _rules(quota_rules: dict[str, object] | None = None) -> QuotaRules:
    """Возвращает детерминированные правила без влияния внешнего окружения."""
    return QuotaRules.from_config(quota_rules, env={})


def test_date_only_reset_uses_end_of_utc_day() -> None:
    """Дата без времени задаёт конец указанного дня UTC (00:00Z следующих суток)."""
    rules = _rules()
    now_ts = _ts("2026-12-28T13:45:33Z")
    text = "You hit your weekly limit · resets Dec 30"
    expected = _ts("2026-12-31T00:00:00Z") - now_ts

    assert expected == pytest.approx(209667.0)
    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(expected)]

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.is_quota is True
    assert result.reason == "quota"
    assert result.retry_allowed is False
    assert result.reset_s == pytest.approx(expected)


@pytest.mark.parametrize(
    "text",
    [
        "resets Dec 30, 6pm (Europe/Moscow)",
        "resets Dec 30 at 6:00pm (Europe/Moscow)",
    ],
)
def test_timed_date_with_tz(text: str) -> None:
    """Поддерживаются оба разделителя времени (запятая и `at`) с явной таймзоной."""
    rules = _rules()
    now_ts = _ts("2026-12-28T13:45:33Z")
    expected = _ts("2026-12-30T15:00:00Z") - now_ts

    assert expected == pytest.approx(177267.0)
    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(expected)]

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.is_quota is True
    assert result.reset_s == pytest.approx(expected)


def test_dec_to_jan_rollover() -> None:
    """Дата в начале января в конце декабря переносится на следующий год."""
    rules = _rules()
    now_ts = _ts("2026-12-30T12:00:00Z")
    text = "resets Jan 2"
    expected = _ts("2027-01-03T00:00:00Z") - now_ts

    assert expected == pytest.approx(302400.0)
    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(expected)]

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.is_quota is True
    assert result.reset_s == pytest.approx(expected)


@pytest.mark.parametrize(
    ("now_iso", "text"),
    [
        # 2026-12-30 18:00 PST (UTC-8) == 2026-12-31T02:00:00Z
        ("2026-12-31T02:00:00Z", "resets Dec 30"),
        ("2027-01-01T02:00:00Z", "resets Dec 31"),
    ],
)
def test_tz_skew_date_only_does_not_hit_max_cooldown(now_iso: str, text: str) -> None:
    """Сдвиг даты из-за часового пояса остаётся в пределах суток, а не cooldown_max_s."""
    rules = _rules()
    now_ts = _ts(now_iso)

    parsed = parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s)
    assert len(parsed) == 1
    assert 0.0 < parsed[0] <= 86400.0
    assert parsed[0] == pytest.approx(79200.0)

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.reset_s <= 86400.0
    assert result.reset_s != rules.cooldown_max_s
    assert result.reset_s == pytest.approx(79200.0)


def test_future_date_beyond_cooldown_max_is_clamped() -> None:
    """Валидная будущая дата дальше cooldown_max_s ограничивается этим максимумом."""
    rules = _rules()
    now_ts = _ts("2026-12-30T12:00:00Z")
    text = "resets Jan 10"

    parsed = parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s)
    assert parsed == [pytest.approx(993600.0)]
    assert parsed[0] > rules.cooldown_max_s

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.is_quota is True
    assert result.reset_s == rules.cooldown_max_s
    assert result.reset_s == pytest.approx(604800.0)


@pytest.mark.parametrize(
    "now_iso",
    [
        "2027-02-28T12:00:00Z",
        "2027-03-01T12:00:00Z",
    ],
)
def test_invalid_non_leap_feb_29_falls_back_to_default(now_iso: str) -> None:
    """Невалидный Feb 29 в невисокосном году возвращает [] и cooldown_default_s."""
    rules = _rules()
    now_ts = _ts(now_iso)
    text = "resets Feb 29"

    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s) == []

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.reset_s == rules.cooldown_default_s
    assert result.reset_s == pytest.approx(3600.0)
    assert result.reset_s != rules.cooldown_max_s

    quota_result = classify_429({}, "You hit your weekly limit · resets Feb 29".encode("utf-8"), rules, now_s=now_ts)
    assert quota_result.is_quota is True
    assert quota_result.reset_s == rules.cooldown_default_s


def test_valid_leap_feb_29() -> None:
    """В високосном 2028 году `resets Feb 29` указывает на 2028-03-01T00:00:00Z."""
    rules = _rules()
    now_ts = _ts("2028-02-28T12:00:00Z")
    text = "resets Feb 29"
    expected = _ts("2028-03-01T00:00:00Z") - now_ts

    assert expected == pytest.approx(129600.0)
    parsed = parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s)
    assert parsed == [pytest.approx(expected)]
    assert parsed[0] <= 48.0 * 3600.0

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.reset_s == pytest.approx(129600.0)


@pytest.mark.parametrize("tz_name", ["Invalid/No_Such_TZ", "//Invalid"])
def test_invalid_tz_name_does_not_crash_and_uses_utc(tz_name: str) -> None:
    """Неизвестная или некорректная таймзона безопасно деградирует к UTC."""
    rules = _rules()
    now_ts = _ts("2026-12-28T13:45:33Z")
    text = f"resets Dec 30, 6pm ({tz_name})"
    expected = _ts("2026-12-30T18:00:00Z") - now_ts

    assert expected == pytest.approx(188067.0)
    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(expected)]

    result = classify_429({}, text.encode("utf-8"), rules, now_s=now_ts)
    assert result.is_quota is True
    assert result.reset_s == pytest.approx(expected)


def test_dst_fold_and_gap_handling() -> None:
    """Корректно различает неоднозначный осенний fold и отбрасывает весенний gap."""
    rules = _rules()

    # America/New_York fall-back 2026-11-01: 01:30 бывает в 05:30Z (EDT) и 06:30Z (EST).
    fold_text = "resets Nov 1, 1:30am (America/New_York)"
    before_first = _ts("2026-11-01T05:00:00Z")
    between_folds = _ts("2026-11-01T05:45:00Z")
    assert parse_date_reset_seconds(fold_text, before_first, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(1800.0)]
    assert parse_date_reset_seconds(fold_text, between_folds, cooldown_max_s=rules.cooldown_max_s) == [pytest.approx(2700.0)]

    # America/New_York spring-forward 2026-03-08: 02:30 не существует.
    gap_text = "resets Mar 8, 2:30am (America/New_York)"
    before_gap = _ts("2026-03-08T05:00:00Z")
    assert parse_date_reset_seconds(gap_text, before_gap, cooldown_max_s=rules.cooldown_max_s) == []
    gap_result = classify_429({}, gap_text.encode("utf-8"), rules, now_s=before_gap)
    assert gap_result.reset_s == rules.cooldown_default_s


def test_timed_date_suppresses_stray_bare_clock_match() -> None:
    """При наличии распознанной даты с временем bare-clock паттерны не добавляют лишний сброс."""
    now_ts = _ts("2026-12-30T14:00:00Z")
    default_rules = _rules()
    text = "You hit your weekly limit · resets Dec 30, 6pm (Europe/Moscow) · resets 11pm (UTC)"

    # 18:00 MSK == 15:00Z (+3600s), тогда как bare-clock 23:00Z дал бы +32400s.
    assert parse_date_reset_seconds(text, now_ts, cooldown_max_s=default_rules.cooldown_max_s) == [pytest.approx(3600.0)]
    default_res = classify_429({}, text.encode("utf-8"), default_rules, now_s=now_ts)
    assert default_res.is_quota is True
    assert default_res.reset_s == pytest.approx(3600.0)

    custom_rules = _rules(
        {
            "reset_body_patterns": [
                r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\s*\((?P<tz>[A-Za-z0-9_/\-+]+)\)",
            ]
        }
    )
    custom_text = "You hit your weekly limit · resets Dec 30, 6pm (Europe/Moscow) · 11pm (UTC)"
    custom_res = classify_429({}, custom_text.encode("utf-8"), custom_rules, now_s=now_ts)
    assert custom_res.is_quota is True
    assert custom_res.reset_s == pytest.approx(3600.0)
