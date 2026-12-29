"""Тесты разбора текстовых дат сброса квоты и интеграции с classify_429."""

from __future__ import annotations

import importlib.util
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.bridge_env_schema import HUB_ALLOWED_COMMON_KEYS
from core.quarantine_machine.config import QuarantineConfig
from core.quarantine_outcome import parse_retry_after_seconds, refusal_view, terminal_outcome
from core.quota_classifier import QuotaRules, classify_429
from core.quota_reset_date import parse_date_reset_seconds, parse_http_date_retry_after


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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets Jan 2, at 05:xx", []),
        ("resets Jan 2, at ", []),
        ("resets Jan 2 05:00 (UTC+02:00)", [97200.0]),
        ("resets Jan 2 05:00 (GMT-03:00)", [115200.0]),
        ("resets Jan 2 05:00 (UTC+02)", [97200.0]),
        ("resets Jan 2 05:00 (GMT-03:30)", [117000.0]),
        ("resets Jan 2 05:00 (UTC+99:00)", []),
    ],
)
def test_reset_clock_tail_and_fixed_offsets(text: str, expected: list[float]) -> None:
    now = _ts("2027-01-01T00:00:00Z")
    assert parse_date_reset_seconds(text, now, cooldown_max_s=_rules().cooldown_max_s) == expected


def test_reset_long_whitespace_does_not_backtrack_excessively() -> None:
    text = "resets Jan 2 " + " " * 65536 + "x"
    now = _ts("2027-01-01T00:00:00Z")
    limit = _rules().cooldown_max_s
    start = time.perf_counter()
    parsed = parse_date_reset_seconds(text, now, cooldown_max_s=limit)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.050
    assert parsed == [172800.0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Wed, 30 Dec 2026 00:02:00 GMT", 120.0),
        ("Tue, 29 Dec 2026 23:59:59 GMT", 0.0),
        ("not-a-date", None),
        ("Wed, 99 Dec 2026 00:00:00 GMT", None),
        (True, None),
        (123, None),
    ],
)
def test_http_date_retry_after(raw: object, expected: float | None) -> None:
    assert parse_http_date_retry_after(raw, _ts("2026-12-30T00:00:00Z")) == expected


def test_quarantine_clamps_http_date_but_terminal_outcome_keeps_raw_delta() -> None:
    cfg = QuarantineConfig(QUOTA_RESET_MIN_SECONDS=10, QUOTA_RESET_MAX_SECONDS=90)
    now = _ts("2026-12-30T00:00:00Z")
    headers = {"Retry-After": "Wed, 30 Dec 2026 00:02:00 GMT"}
    assert parse_retry_after_seconds(headers, cfg, now_s=now) == 90.0
    assert parse_retry_after_seconds(headers, cfg, now_s=now + 60) == 60.0
    assert parse_retry_after_seconds(headers, cfg, now_s=now + 119) == 10.0
    assert parse_retry_after_seconds({"Retry-After": "not-a-date"}, cfg, now_s=now) is None
    outcome = terminal_outcome(refusal_view(429, headers), model_id="m", request_id="r", transport="http", now_s=now)
    assert outcome is not None and outcome.quota_reset_seconds == 120.0


def test_claude_rate_limit_uses_text_without_resets_at(monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path(__file__).resolve().parents[1] / "bridges/claude-p-bridge/claude_rate_limit.py"
    spec = importlib.util.spec_from_file_location("_quota_test_claude_rate_limit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    result = {"api_error_status": 429, "result": "You hit your weekly limit · resets Dec 30"}
    info = module.parse_claude_rate_limit({"result": result}, now_epoch=_ts("2026-12-30T12:00:00Z"))
    assert info is not None
    assert info.resets_at_epoch == _ts("2026-12-31T00:00:00Z")
    assert info.retry_after_s == 43200


def test_hub_allows_quota_signal_settings() -> None:
    assert "BRIDGE_SLIDING_QUARANTINE_RESPECT_QUOTA_SIGNAL" in HUB_ALLOWED_COMMON_KEYS
    assert "BRIDGE_SLIDING_QUARANTINE_QUOTA_CEILING_MAX_S" in HUB_ALLOWED_COMMON_KEYS
