"""Разбор текстовых дат сброса квоты и HTTP-дат из Retry-After."""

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
    r"\s+(?P<day>\d{1,2})\b",
    re.IGNORECASE | re.ASCII,
)
# Оба этапа распознают и повреждённые маркеры. После пробела пропускаем слова вроде amount.
_AMPM_RE = re.compile(
    r"(?:am|pm)(?:\b(?!:)|:\w*|[a-z0-9_]+)"
    r"|[ \t]+(?:am|pm)(?:\b(?!:)|:\w*|[0-9_]+|[a-z]{1,2}\b)",
    re.IGNORECASE,
)
_TIME_PREFIX_RE = re.compile(
    r"(?:[ \t]*,[ \t]*|[ \t]+)(?:at\b[ \t]*|"
    rf"(?=\d{{1,2}}(?::|{_AMPM_RE.pattern})))|(?=:\d)",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(r"(?P<hour>[0-9]{1,2})(?::(?P<minute>[0-9]{2}))?")
_CLOCK_TAIL_RE = re.compile(r"[\w:]")
_TZ_RE = re.compile(r"\s*\(\s*([A-Za-z0-9_/+:-]+)\s*\)")
_OFFSET_START_RE = re.compile(r"\s*\(\s*(?:UTC|GMT)\s*[+-]", re.IGNORECASE)
_OFFSET_RE = re.compile(r"(?:UTC|GMT)([+-])([0-9]{2})(?::([0-9]{2}))?", re.IGNORECASE)


def _resolve_tz(tz_name: str | None) -> ZoneInfo | timezone | None:
    if not tz_name:
        return timezone.utc
    if tz_name.upper().startswith(("UTC+", "UTC-", "GMT+", "GMT-")):
        offset = _OFFSET_RE.fullmatch(tz_name)
        if not offset:
            return None
        sign, hh, mm = offset.groups()
        hours, minutes = int(hh), int(mm or 0)
        if hours > 23 or minutes > 59:
            return None
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(-delta if sign == "-" else delta)
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return timezone.utc


def _parse_clock(text: str, pos: int) -> tuple[tuple[int, int], int] | None:
    """Возвращает время и позицию после полного суффикса AM/PM."""
    match = _CLOCK_RE.match(text, pos)
    if not match:
        return None
    hour = int(match["hour"])
    minute = int(match["minute"] or 0)
    if minute > 59:
        return None
    end = match.end()
    if suffix := _AMPM_RE.match(text, end):
        token = suffix[0].lstrip().lower()
        if token not in {"am", "pm"} or not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if token == "pm" else 0)
        end = suffix.end()
    elif match["minute"] is None or hour > 23 or _CLOCK_TAIL_RE.match(text, end):
        return None
    return (hour, minute), end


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
        # После явного начала времени или смещения не откатываемся к голой дате.
        pos = day_end
        if prefix := _TIME_PREFIX_RE.match(text, pos):
            parsed = _parse_clock(text, prefix.end())
            if parsed is None:
                continue
            clock, pos = parsed
        zone = _TZ_RE.match(text, pos)
        if not zone and _OFFSET_START_RE.match(text, pos):
            continue
        tz = _resolve_tz(zone[1] if zone else None)
        if tz is None:
            continue
        delta = _date_reset_delta(month, day, clock, tz, now_ts, cooldown_max_s)
        if delta is not None:
            values.append(delta)
    return values


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_HTTP_WEEKDAY = r"(?P<weekday>Sun|Mon|Tue|Wed|Thu|Fri|Sat)"
_HTTP_MONTH = r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_HTTP_CLOCK = r"(?P<clock>[0-9]{2}:[0-9]{2}:[0-9]{2})"
_HTTP_ZONE = r"(?:GMT|UTC|[+-]0000)"
_HTTP_DATE_RE = re.compile(
    rf"{_HTTP_WEEKDAY}, (?P<day>[0-9]{{2}}) {_HTTP_MONTH} (?P<year>[0-9]{{4}}) "
    rf"{_HTTP_CLOCK} {_HTTP_ZONE}"
)
_RFC850_RE = re.compile(
    r"(?P<weekday>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    rf"(?P<day>[0-9]{{2}})-{_HTTP_MONTH}-(?P<year>[0-9]{{2}}) {_HTTP_CLOCK} {_HTTP_ZONE}"
)
_ASCTIME_RE = re.compile(
    rf"{_HTTP_WEEKDAY} {_HTTP_MONTH} (?P<day> [0-9]|[0-9][0-9]) {_HTTP_CLOCK} (?P<year>[0-9]{{4}})"
)


def _rfc850_threshold(now_s: float) -> datetime:
    now = datetime.fromtimestamp(now_s, timezone.utc)
    try:
        return now.replace(year=now.year + 50)
    except ValueError:
        # 29 февраля через 50 лет соответствует 28 февраля.
        return now.replace(year=now.year + 50, day=28)


def _http_date_utc(match: re.Match[str], now_s: float) -> datetime | None:
    """Все допустимые зоны соответствуют UTC, включая неявную зону asctime."""
    year = int(match["year"])
    month = _MONTHS[match["month"].lower()]
    day = int(match["day"])
    hour, minute, second = map(int, match["clock"].split(":"))
    if second > 60:
        return None
    if len(match["year"]) == 2:
        threshold = _rfc850_threshold(now_s)
        year = threshold.year - (threshold.year - year) % 100
        # 29 февраля может существовать только в предыдущем веке.
        if (year, month, day, hour, minute, second) > (
            threshold.year, threshold.month, threshold.day, threshold.hour, threshold.minute, threshold.second
        ):
            year -= 100
    if _WEEKDAYS[date(year, month, day).weekday()] != match["weekday"][:3]:
        return None
    dt = datetime(year, month, day, hour, minute, min(second, 59), tzinfo=timezone.utc)
    return dt + timedelta(seconds=1) if second == 60 else dt


def parse_http_date_retry_after(raw: object, now_s: float) -> float | None:
    """Секунды до HTTP-даты, 0.0 для истёкшей даты и None для битого заголовка."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("latin-1")
    if not isinstance(raw, str) or isinstance(now_s, bool):
        return None
    value = raw.strip(" \t")
    match = _HTTP_DATE_RE.fullmatch(value) or _RFC850_RE.fullmatch(value) or _ASCTIME_RE.fullmatch(value)
    if not match:
        return None
    try:
        if not math.isfinite(now_s):
            return None
        dt = _http_date_utc(match, now_s)
        if dt is None:
            return None
        delta = dt.timestamp() - now_s
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return max(0.0, delta) if math.isfinite(delta) else None
