"""Разбор текстовых дат сброса квоты вида `resets Dec 30[, 2pm (TZ)]`."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DAY_S = 86400.0
_ROLLOVER_BACK_S, _ROLLOVER_FWD_S = 180.0 * _DAY_S, 14.0 * _DAY_S
_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_DATE_RESET_RE = re.compile(
    r"\bresets?\s+(?P<month>january|february|march|april|may|june|july|august|"
    r"september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)"
    r"\s+(?P<day>\d{1,2})\b(?:(?:,\s*(?:at\s+)?|\s+at\s+|\s+)"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\b)?"
    r"(?:\s*\((?P<tz>[A-Za-z0-9_/\-+]+)\))?",
    re.IGNORECASE | re.ASCII,
)


def _resolve_tz(tz_name: str | None) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(tz_name) if tz_name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _valid_local_timestamps(year: int, month: int, day: int, hour: int, minute: int, tz: ZoneInfo | timezone) -> list[float]:
    """Валидные UTC-timestamp локального времени (проверка DST fold/gap)."""
    timestamps: list[float] = []
    for fold in (0, 1):
        cand = datetime(year, month, day, hour, minute, tzinfo=tz, fold=fold)
        utc_dt = cand.astimezone(timezone.utc)
        rt = utc_dt.astimezone(tz)
        if rt.replace(tzinfo=None) == cand.replace(tzinfo=None) and rt.fold == fold:
            ts = utc_dt.timestamp()
            if ts not in timestamps:
                timestamps.append(ts)
    return sorted(timestamps)


def _anchor_ts(year: int, month: int, day: int, clock: tuple[int, int] | None, tz: ZoneInfo | timezone, now_ts: float) -> float | None:
    if clock is None:
        nxt = date(year, month, day) + timedelta(days=1)
        cands = _valid_local_timestamps(nxt.year, nxt.month, nxt.day, 0, 0, tz)
    else:
        cands = _valid_local_timestamps(year, month, day, clock[0], clock[1], tz)
    return next((ts for ts in cands if ts > now_ts), cands[-1]) if cands else None


def _leap_fallback(base_year: int, clock: tuple[int, int] | None, tz: ZoneInfo | timezone, now_ts: float, cooldown_max_s: float) -> float | None:
    for offset in range(1, 9):
        for alt_year in (base_year + offset, base_year - offset):
            if not (1 <= alt_year <= 9999):
                continue
            try:
                anchor = _anchor_ts(alt_year, 2, 29, clock, tz, now_ts)
            except (ValueError, OverflowError):
                continue
            if anchor is not None and math.isfinite(anchor - now_ts) and 0.0 < anchor - now_ts <= cooldown_max_s:
                return anchor - now_ts
    return None


def _date_reset_delta(month: int, day: int, clock: tuple[int, int] | None, tz: ZoneInfo | timezone, now_ts: float, cooldown_max_s: float) -> float | None:
    try:
        current_year = datetime.fromtimestamp(now_ts, tz=tz).year
    except (ValueError, OverflowError, OSError):
        return None
    target_year = current_year
    try:
        anchor = _anchor_ts(target_year, month, day, clock, tz, now_ts)
        if anchor is None:
            return None
        if anchor - now_ts > _ROLLOVER_BACK_S:
            target_year -= 1
        elif now_ts - anchor > _ROLLOVER_FWD_S:
            target_year += 1
        if target_year != current_year:
            anchor = _anchor_ts(target_year, month, day, clock, tz, now_ts)
        if anchor is None:
            return None
    except ValueError:
        return _leap_fallback(target_year, clock, tz, now_ts, cooldown_max_s) if (month, day) == (2, 29) else None
    except OverflowError:
        return None
    if clock is None and 0.0 <= now_ts - anchor <= _DAY_S:
        anchor += _DAY_S
    delta = anchor - now_ts
    return delta if math.isfinite(delta) and delta > 0.0 else None


def parse_date_reset_seconds(text: str, now_ts: float, *, cooldown_max_s: float) -> list[float]:
    """Возвращает секунды до сброса для всех распознанных дат в тексте."""
    if not math.isfinite(now_ts):
        return []
    values: list[float] = []
    for m in _DATE_RESET_RE.finditer(text):
        day_end = m.end("day")
        if day_end < len(text) and text[day_end].isalnum():
            continue
        month = _MONTHS.get(m.group("month").lower())
        if month is None:
            continue
        day = int(m.group("day"))
        clock: tuple[int, int] | None = None
        hour_s, ampm = m.group("hour"), m.group("ampm")
        if hour_s is not None and ampm is not None:
            hr, mn = int(hour_s), int(m.group("minute") or "0")
            if not (1 <= hr <= 12) or not (0 <= mn <= 59):
                continue
            clock = ((hr % 12) + (12 if ampm.lower() == "pm" else 0), mn)
        delta = _date_reset_delta(month, day, clock, _resolve_tz(m.group("tz")), now_ts, cooldown_max_s)
        if delta is not None:
            values.append(delta)
    return values
