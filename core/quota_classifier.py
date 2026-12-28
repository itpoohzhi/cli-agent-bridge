"""Настраиваемая классификация квотных и временных HTTP 429."""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.quota_reset_date import parse_date_reset_seconds

# Без произвольного порога длины (заменяет {0,40}): однострочная именная группа
# наблюдаемых сообщений `hit your [<modifiers>] limit` без пересечения границ предложений.
# Границы старта и `limit` согласованы с `[A-Za-z0-9_-]+`, а lookahead `limit`/`hit your`
# внутри модификаторов предотвращает квадратичный откат на 64 KiB adversarial-входах.
_BODY_DEFAULT = (
    r"quota|usage[_ ]?limit|insufficient_quota|billing",
    r"\b\d+-hour\s+limit\b|\bweekly\s+limit\b"
    r"|(?<![A-Za-z0-9_-])hit[ \t]+your[ \t]+"
    r"(?:(?!(?:limit(?![A-Za-z0-9_-])|hit[ \t]+your(?![A-Za-z0-9_-])))[A-Za-z0-9_-]+[ \t]+)*"
    r"limit(?![A-Za-z0-9_-])",
)
_RESET_DEFAULT = (
    r"\bresets?\s+in\s+(?P<duration>(?:\d+(?:\.\d+)?\s*[dhms]\s*)+)",
    r"\bresets?\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\s*\((?P<tz>[A-Za-z0-9_/\-+]+)\)",
)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _number(env: Mapping[str, str], name: str, default: float) -> float:
    value = float(env.get(name, str(default)))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return value


def _entries(
    config: Mapping[str, object], env: Mapping[str, str], key: str, default: tuple[str, ...]
) -> tuple[str, ...]:
    values = config.get(key, default)
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{key} must be a list of strings")
    items = cast(Sequence[object], values)
    if any(not isinstance(v, str) for v in items):
        raise ValueError(f"{key} must be a list of strings")
    extra = [v.strip() for v in env.get("BRIDGE_QUOTA_" + key.upper(), "").split(",")]
    return cast(tuple[str, ...], tuple(items)) + tuple(v for v in extra if v)


@dataclass(frozen=True, slots=True, kw_only=True)
class QuotaRules:
    """Скомпилированные правила и пределы, неизменяемые после загрузки."""

    body_patterns: tuple[re.Pattern[str], ...]
    error_codes: frozenset[str]
    reset_body_patterns: tuple[re.Pattern[str], ...]
    cooldown_max_s: float
    cooldown_default_s: float
    reset_threshold_s: float
    transient_max_wait_s: float
    body_max_bytes: int
    epoch_threshold_s: float = 1_000_000_000

    @classmethod
    def from_config(
        cls,
        quota_rules: Mapping[str, object] | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> QuotaRules:
        """Дополняет правила YAML переменными окружения, без вендорских исключений."""
        config: Mapping[str, object] = {} if quota_rules is None else quota_rules
        environ = os.environ if env is None else env
        return cls(
            body_patterns=tuple(
                re.compile(p, re.IGNORECASE)
                for p in _entries(config, environ, "body_patterns", _BODY_DEFAULT)
            ),
            error_codes=frozenset(
                v.casefold()
                for v in _entries(config, environ, "error_codes", ("insufficient_quota",))
            ),
            reset_body_patterns=tuple(
                re.compile(p, re.IGNORECASE)
                for p in _entries(config, environ, "reset_body_patterns", _RESET_DEFAULT)
            ),
            cooldown_max_s=_number(environ, "BRIDGE_QUOTA_COOLDOWN_MAX_S", 604800),
            cooldown_default_s=_number(environ, "BRIDGE_QUOTA_COOLDOWN_DEFAULT_S", 3600),
            reset_threshold_s=_number(environ, "BRIDGE_QUOTA_RESET_THRESHOLD_S", 3600),
            transient_max_wait_s=_number(environ, "BRIDGE_TRANSIENT_429_MAX_WAIT_S", 5),
            body_max_bytes=max(1, int(_number(environ, "BRIDGE_QUOTA_BODY_MAX_BYTES", 65536))),
            epoch_threshold_s=_number(environ, "BRIDGE_QUOTA_EPOCH_THRESHOLD", 1_000_000_000),
        )


@dataclass(frozen=True, slots=True)
class QuotaClassification:
    """Решение классификатора; квота всегда запрещает повтор той же модели."""

    is_quota: bool
    reason: str
    reset_s: float
    retry_after_s: float | None
    retry_allowed: bool


def _duration_seconds(text: str) -> float | None:
    cursor, total = 0, 0.0
    for match in _DURATION_PART.finditer(text):
        if text[cursor : match.start()].strip():
            return None
        total += float(match[1]) * _UNIT_SECONDS[match[2].lower()]
        cursor = match.end()
    return total if cursor and not text[cursor:].strip() else None


def _header_seconds(
    value: str, now_s: float, epoch: bool = False, epoch_threshold_s: float = 1_000_000_000
) -> float | None:
    """Числа меньше порога epoch — относительные секунды, а не Unix-время 1970 года."""
    numeric = True
    try:
        seconds = float(value)
    except ValueError:
        numeric = False
        duration = _duration_seconds(value)
        if duration is not None:
            return duration
        try:
            date = parsedate_to_datetime(value)
            seconds = date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()
        except (ValueError, TypeError, OverflowError):
            return None
        epoch = True
    if not math.isfinite(seconds):
        return None
    if numeric and epoch and seconds < epoch_threshold_s:
        epoch = False
    return max(0.0, seconds - now_s if epoch else seconds)


def _parse_clock_hm(groups: Mapping[str, str | None]) -> tuple[int, int, str] | None:
    hour_text, ampm, tz_name = groups.get("hour"), groups.get("ampm"), groups.get("tz")
    if hour_text is None or ampm is None or tz_name is None:
        return None
    hour_raw, minute = int(hour_text), int(groups.get("minute") or "0")
    if not (1 <= hour_raw <= 12) or not (0 <= minute <= 59):
        return None
    return (hour_raw % 12) + (12 if ampm.lower() == "pm" else 0), minute, tz_name


def _valid_clock_timestamps(day: date, hour: int, minute: int, tz: ZoneInfo) -> list[float]:
    """Возвращает реальные UTC-timestamp для локального времени (fold 0 и 1, с проверкой round-trip)."""
    timestamps: list[float] = []
    for fold in (0, 1):
        cand = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz, fold=fold)
        utc_dt = cand.astimezone(timezone.utc)
        roundtrip = utc_dt.astimezone(tz)
        if roundtrip.replace(tzinfo=None) != cand.replace(tzinfo=None) or roundtrip.fold != fold:
            continue
        ts = utc_dt.timestamp()
        if ts not in timestamps:
            timestamps.append(ts)
    return sorted(timestamps)


def _clock_reset_seconds(groups: Mapping[str, str | None], now_s: float) -> float | None:
    """Ближайший будущий timestamp на текущей дате (fold 0/1), иначе на +1 дне.

    Если на текущей локальной дате время не существует (весенний пропуск DST), сразу
    возвращается None (fallback к rules.cooldown_default_s) без переноса на +1 день;
    перенос на +1 день выполняется только после валидного прошедшего времени.
    """
    parsed = _parse_clock_hm(groups)
    if parsed is None:
        return None
    hour, minute, tz_name = parsed
    try:
        tz = ZoneInfo(tz_name)
        base_date = datetime.fromtimestamp(now_s, tz=tz).date()
        for day_offset in (0, 1):
            candidates = _valid_clock_timestamps(base_date + timedelta(days=day_offset), hour, minute, tz)
            if not candidates:
                return None
            for ts in candidates:
                if ts > now_s:
                    delta = ts - now_s
                    return delta if math.isfinite(delta) else None
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        return None
    return None


def _body_resets(text: str, rules: QuotaRules, *, now_s: float | None = None) -> list[float]:
    anchor = time.time() if now_s is None else now_s
    values = parse_date_reset_seconds(text, anchor, cooldown_max_s=rules.cooldown_max_s)
    has_date = bool(values)
    for pattern in rules.reset_body_patterns:
        for match in pattern.finditer(text):
            groups = match.groupdict()
            if groups.get("hour") is not None:
                if has_date:
                    continue
                value = _clock_reset_seconds(groups, anchor)
            else:
                duration = groups.get("duration")
                value = _duration_seconds(duration if duration is not None else match[0])
            if value is not None:
                values.append(value)
    return values


def _quota_body(text: str, rules: QuotaRules) -> bool:
    if any(pattern.search(text) for pattern in rules.body_patterns):
        return True
    try:
        payload = cast(object, json.loads(text))
    except (ValueError, RecursionError):
        return False
    error = cast(Mapping[str, object], payload).get("error") if isinstance(payload, dict) else None
    return isinstance(error, dict) and any(
        isinstance(value, str) and value.casefold() in rules.error_codes
        for key in ("code", "type")
        for value in (cast(Mapping[str, object], error).get(key),)
    )


def classify_429(
    headers: Mapping[str, str] | Sequence[tuple[str, str]],
    body: bytes,
    rules: QuotaRules,
    now_s: float | None = None,
) -> QuotaClassification:
    """Классифицирует 429 по ограниченному телу и максимуму сроков сброса."""
    now = time.time() if now_s is None else now_s
    text = body[: rules.body_max_bytes].decode("utf-8", errors="replace")
    resets = _body_resets(text, rules, now_s=now)
    retry_after = None
    pairs = headers.items() if isinstance(headers, Mapping) else headers
    for name, value in pairs:
        name = name.lower()
        if name != "retry-after" and not name.startswith("x-ratelimit-reset-"):
            continue
        seconds = _header_seconds(
            value, now, epoch=name != "retry-after", epoch_threshold_s=rules.epoch_threshold_s
        )
        if seconds is not None:
            resets.append(seconds)
            if name == "retry-after":
                retry_after = max(retry_after or 0, seconds)
    is_quota = _quota_body(text, rules) or max(resets, default=0) > rules.reset_threshold_s
    reset_s = min(rules.cooldown_max_s, max(resets, default=rules.cooldown_default_s))
    return QuotaClassification(
        is_quota,
        "quota" if is_quota else "transient",
        reset_s,
        retry_after,
        not is_quota and retry_after is not None and retry_after <= rules.transient_max_wait_s,
    )
