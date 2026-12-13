"""Layer 1 чистый zero-I/O слой качества телеметрии: редакция, коэрция ts, классификация и аудит."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from core.telemetry_contracts import EventIdentity, QualityReport

__all__ = (
    "MAX_VALID_TS_EPOCH", "REDACTED_MARKER", "audit_quality_batch", "build_event_identity",
    "classify_error_and_rate_limit", "coerce_ts_epoch", "redact_sensitive_text",
)

MAX_VALID_TS_EPOCH: float = 4_102_444_800.0
REDACTED_MARKER: str = "[REDACTED]"

_REDACT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(?:authorization|proxy-authorization)\s*+[:=]\s*+(?:bearer|basic|token|digest)\s++[^\s,;}]++"), REDACTED_MARKER),
    (re.compile(r"(?i)\b(?:bearer|basic)\s++[A-Za-z0-9._\-+/~=]++"), REDACTED_MARKER),
    (re.compile(
        r"\b(?:sk-[A-Za-z0-9_.\-]{6,}+|sk_live_[A-Za-z0-9_\-]{6,}+|rk-[A-Za-z0-9_\-]{6,}+"
        r"|AIza[0-9A-Za-z_\-]{8,}+|gh[pousr]_[A-Za-z0-9]{8,}+|github_pat_[A-Za-z0-9_]{10,}+"
        r"|glpat-[A-Za-z0-9_\-]{6,}+|AKIA[0-9A-Z]{12,}+|xox[baprs]-[A-Za-z0-9\-]{6,}+)"
    ), REDACTED_MARKER),
    (re.compile(
        r"(?i)(?:\\?[\"'])?(?:api[_-]?key|token|secret|password|passwd|pwd|authorization|client_secret|key)(?:\\?[\"'])?"
        r"\s*+[:=]\s*+(?:\\\"(?>(?:[^\"\\]++|\\\\\\\\|\\\\\\\"|\\{1,3}+[^\"\\])*)(?:\\{0,2}\"|\\*$)"
        r"|\\'(?>(?:[^'\\]++|\\\\\\\\|\\\\\\'|\\{1,3}+[^'\\])*)(?:\\{0,2}'|\\*$)"
        r"|\"(?>(?:\\[\s\S]|[^\"\\])*)(?:\"|\\?$)|'(?>(?:\\[\s\S]|[^'\\])*)(?:'|\\?$)|[^\s,;}]++)"
    ), REDACTED_MARKER),
)

_RATE_LIMIT_RE: re.Pattern[str] = re.compile(r"(?i)(?:rate[\s_-]*+limit|\brate\b|\bquota\b|\blimit(?:ed|s)?\b|too\s++many|throttl\w*+)")
_URL_SCHEME_CHARS: frozenset[str] = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_BASE64URL_CHARS: frozenset[str] = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_URL_AUTH_STOP_RE: re.Pattern[str] = re.compile(r"[/\s\"']")


def _is_valid_epoch(value: float) -> bool:
    if isinstance(value, bool):
        return False
    try:
        numeric = float(value)
    except (ValueError, TypeError, OverflowError):
        return False
    return math.isfinite(numeric) and 0.0 < numeric <= MAX_VALID_TS_EPOCH


def _parse_iso_epoch(ts_iso: str) -> float | None:
    raw = ts_iso.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    epoch = parsed.timestamp()
    return epoch if _is_valid_epoch(epoch) else None


def _has_url_scheme(text: str, scheme_end: int) -> bool:
    pos = scheme_end - 1
    while pos >= 0 and text[pos] in _URL_SCHEME_CHARS:
        if text[pos].isascii() and text[pos].isalpha():
            return True
        pos -= 1
    return False


def _redact_url_credentials(text: str) -> tuple[str, bool]:
    """Линейная O(N) редакция user:pass@ в URL без lookbehind и backtracking."""
    parts: list[str] = []
    out_pos, search_pos, length = 0, 0, len(text)
    while (idx := text.find("://", search_pos)) >= 0:
        auth_start = idx + 3
        if not _has_url_scheme(text, idx):
            search_pos = auth_start
            continue
        stop = _URL_AUTH_STOP_RE.search(text, auth_start)
        auth_end = stop.start() if stop is not None else length
        colon_idx = text.find(":", auth_start, auth_end)
        at_idx = text.rfind("@", auth_start, auth_end)
        if colon_idx >= auth_start and at_idx > colon_idx + 1:
            parts.extend((text[out_pos:auth_start], f"{REDACTED_MARKER}@"))
            out_pos = at_idx + 1
        search_pos = max(auth_start, auth_end - 1)
    if not parts:
        return text, False
    parts.append(text[out_pos:])
    return "".join(parts), True


def _scan_b64url(text: str, pos: int, length: int) -> int:
    while pos < length and text[pos] in _BASE64URL_CHARS:
        pos += 1
    return pos


def _redact_jwt_tokens(text: str) -> tuple[str, bool]:
    """Линейная O(N) редакция JWT с границей по alnum/_ без backtracking."""
    parts: list[str] = []
    out_pos, search_pos, length = 0, 0, len(text)
    while (idx := text.find("eyJ", search_pos)) >= 0:
        if idx > 0 and (text[idx - 1].isalnum() or text[idx - 1] == "_"):
            search_pos = idx + 3
            continue
        j = _scan_b64url(text, idx + 3, length)
        if j >= length or text[j] != ".":
            search_pos = j
            continue
        if j - idx < 7:
            search_pos = j + 1
            continue
        k = _scan_b64url(text, j + 1, length)
        if k - (j + 1) < 4 or k >= length or text[k] != ".":
            search_pos = j + 1
            continue
        end = _scan_b64url(text, k + 1, length)
        parts.extend((text[out_pos:idx], REDACTED_MARKER))
        out_pos = search_pos = end
    if not parts:
        return text, False
    parts.append(text[out_pos:])
    return "".join(parts), True


def redact_sensitive_text(text: str) -> tuple[str, bool]:
    """Заменяет секреты маркером [REDACTED] и возвращает флаг изменения."""
    current, redacted = _redact_url_credentials(text)
    for pattern, replacement in _REDACT_RULES:
        current, count = pattern.subn(replacement, current)
        if count > 0:
            redacted = True
    current, jwt_redacted = _redact_jwt_tokens(current)
    return current, redacted or jwt_redacted


def coerce_ts_epoch(ts_epoch: float, ts_iso: str, fallback_epoch: float = 0.0) -> tuple[float, bool]:
    """Валидирует ts_epoch; битое значение коэрсится из ts_iso или безопасного fallback."""
    if _is_valid_epoch(ts_epoch):
        return float(ts_epoch), False
    parsed = _parse_iso_epoch(ts_iso)
    if parsed is not None:
        return parsed, True
    if _is_valid_epoch(fallback_epoch):
        return float(fallback_epoch), True
    return 0.0, True


def classify_error_and_rate_limit(status_code: int, raw_error: str) -> tuple[str, bool]:
    """Редактирует ошибку и явно классифицирует 502 (rate_limit_502/bad_gateway) и 429."""
    cleaned, _ = redact_sensitive_text(raw_error)
    if status_code == 502:
        return ("rate_limit_502" if _RATE_LIMIT_RE.search(cleaned) else "bad_gateway"), True
    if status_code == 429:
        return "rate_limit_429", False
    return cleaned.strip(), False


def _frame_utf8(value: str) -> bytes:
    encoded = value.encode("utf-8")
    return f"{len(encoded)}:".encode("ascii") + encoded + b"\n"


def build_event_identity(source_id: str, event_id: str, canonical_fields: tuple[tuple[str, str], ...]) -> EventIdentity:
    """Строит детерминированный EventIdentity с однозначным SHA-256 по отсортированным парам."""
    hasher = hashlib.sha256()
    for key, value in sorted(canonical_fields):
        hasher.update(_frame_utf8(key))
        hasher.update(_frame_utf8(value))
    return EventIdentity(source_id=source_id, event_id=event_id, payload_hash=hasher.hexdigest())


def _to_epoch_float(value: object) -> float:
    if isinstance(value, bool):
        return math.nan
    if isinstance(value, (int, float, str)):
        try:
            numeric = float(value)
        except (ValueError, TypeError, OverflowError):
            return math.nan
        return numeric if math.isfinite(numeric) else math.nan
    return math.nan


def _to_status_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def audit_quality_batch(rows: Sequence[Mapping[str, object]]) -> QualityReport:
    """Вычисляет QualityReport по батчу событий без мутации входных записей."""
    coerced_ts = redacted_errors = rate_limited_502 = digest_present = 0
    for row in rows:
        raw_iso = row.get("ts_iso")
        ts_iso = raw_iso if isinstance(raw_iso, str) else ""
        _, coerced = coerce_ts_epoch(_to_epoch_float(row.get("ts_epoch")), ts_iso)
        if coerced:
            coerced_ts += 1
        raw_err_obj = row.get("raw_error") if "raw_error" in row else row.get("error_type")
        raw_error = raw_err_obj if isinstance(raw_err_obj, str) else ""
        _, redacted = redact_sensitive_text(raw_error)
        if redacted:
            redacted_errors += 1
        error_type, is_502 = classify_error_and_rate_limit(_to_status_int(row.get("status_code")), raw_error)
        if is_502 and error_type == "rate_limit_502":
            rate_limited_502 += 1
        raw_digest = row.get("history_digest_prefix")
        if isinstance(raw_digest, str) and raw_digest.strip():
            digest_present += 1
    return QualityReport(
        coerced_ts_count=coerced_ts, redacted_error_count=redacted_errors,
        rate_limited_502_count=rate_limited_502, digest_present_count=digest_present, digest_total_count=len(rows),
    )
