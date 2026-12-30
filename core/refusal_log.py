"""Форматирование безопасных строк журнала отказов без операций ввода-вывода."""

from __future__ import annotations

import inspect
import os
import re
import unicodedata
from collections.abc import Callable, Mapping
from typing import Final

from core.attempt_attribution import (
    SECRET_PREFIXES,
    AttemptAttribution,
    sanitize_id,
    sanitize_slot_ref,
)
from core.runtime_env import bounded_int

try:
    from core import log_redaction
except ImportError:
    log_redaction = None

REFUSAL_REASON_MAX_CHARS_ENV: Final[str] = "BRIDGE_REFUSAL_REASON_MAX_CHARS"
REFUSAL_LINE_MAX_BYTES_ENV: Final[str] = "BRIDGE_REFUSAL_LINE_MAX_BYTES"
REFUSAL_ID_MAX_CHARS_ENV: Final[str] = "BRIDGE_REFUSAL_ID_MAX_CHARS"
REFUSAL_SCAN_MAX_BYTES_ENV: Final[str] = "BRIDGE_QUOTA_BODY_MAX_BYTES"

_CLOCK = r"(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?\s*(?i:[ap]m)|(?:[01]?[0-9]|2[0-3]):[0-5][0-9]"
_ZONE = (
    r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z][A-Za-z0-9_+-]*)+"
    r"|[A-Z]{2,5}|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]"
)
_RESET_RE = re.compile(
    rf"(?<![\w:+-])(?P<clock>{_CLOCK})(?:\s*\(\s*|\s+)"
    rf"(?P<zone>{_ZONE})(?![\w/@:+-]|\.[\w@])"
)
_ANSI_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|\Z)"
    r"|(?:\x1b[P\]X^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c]*"
    r"(?:\x07|\x1b\\|\x9c|(?=\x1b)|\Z)"
    r"|\x1b[ -/]*[@-~]"
)
_ACCOUNT_START = r"(?:acct_|account_|usr_|user_)"
_SECRET_START = "|".join(re.escape(prefix) for prefix in SECRET_PREFIXES)
_NON_BEARER_START = "|".join(re.escape(prefix) for prefix in SECRET_PREFIXES if prefix != "Bearer")
_PRIVATE_ID_RE = re.compile(rf"(?<!\w)(?:{_ACCOUNT_START}|{_SECRET_START})", re.IGNORECASE)
_MAIL_LOCAL = r"\w.!#$%&'*+/=?^`{|}~-"
_MAIL_DOMAIN = r"(?:[\w-]+(?:\.[\w-]+)*|\[[^\s\[\]]+\])"
_SECRET_TAIL = r"[^\s\"'<>;,]*"
# Левая граница не даёт повторно сканировать длинную локальную часть email.
_PRIVATE_TEXT_RE = re.compile(
    rf'(?P<email>(?:(?<![{_MAIL_LOCAL}])[{_MAIL_LOCAL}]+|(?<!\\)"(?:[^"\\]|\\.)*")'
    rf"@{_MAIL_DOMAIN})"
    rf"|(?P<secret>(?<!\w)(?i:Bearer(?:[ :=]+[\"']?)?|{_NON_BEARER_START}){_SECRET_TAIL})"
    rf"|(?P<account>(?<!\w)(?i:{_ACCOUNT_START})[\w.-]*)"
)
_MARKERS = {"email": "<email>", "secret": "[REDACTED]", "account": "[ACCOUNT]"}
_LITERAL_TRANSLATION = str.maketrans({"=": ":", "'": " ", '"': " ", "\\": " "})


def _reason_limit(env: Mapping[str, str]) -> int:
    return bounded_int(env, REFUSAL_REASON_MAX_CHARS_ENV, default=256, low=0, high=512)


def _line_limit(env: Mapping[str, str]) -> int:
    return bounded_int(env, REFUSAL_LINE_MAX_BYTES_ENV, default=640, low=480, high=1024)


def _id_limit(env: Mapping[str, str]) -> int:
    return bounded_int(env, REFUSAL_ID_MAX_CHARS_ENV, default=64, low=8, high=64)


def _scan_limit(env: Mapping[str, str]) -> int:
    return bounded_int(env, REFUSAL_SCAN_MAX_BYTES_ENV, default=65536, low=256, high=65536)


def _scan_prefix(text: str, limit: int) -> str:
    data = text[:limit].encode("utf-8", errors="replace")
    if len(data) <= limit and len(text) <= limit:
        return data.decode("utf-8")
    head = data[:limit].decode("utf-8", errors="ignore")
    # Не передаём скрабберу обрывок токена, который он может не распознать.
    if head and head[-1].isspace():
        return head
    parts = head.rsplit(None, 1)
    return parts[0] if len(parts) == 2 else ""


def _clip_utf8(text: str, budget: int) -> str:
    return text.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore")


def extract_reset_pair(text: str) -> tuple[str | None, str | None]:
    """Извлекает время и обозначение зоны без обращения к базе часовых поясов."""
    for match in _RESET_RE.finditer(text):
        zone = match["zone"]
        if _PRIVATE_ID_RE.search(zone) is None:
            return "".join(match["clock"].split()), zone
    return None, None


def _safe_log_id(value: str | None, limit: int, default: str = "unknown") -> str:
    clean = sanitize_id(value, default=default, max_chars=limit)
    return default if _PRIVATE_ID_RE.search(clean) is not None else clean


def _private_marker(match: re.Match[str]) -> str:
    return _MARKERS[match.lastgroup or "secret"]


def _scrub_scanned(text: str, extra_code: str) -> str:
    visible = "".join(
        " " if char.isspace() else char
        for char in _ANSI_RE.sub("", text)
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    clean = _PRIVATE_TEXT_RE.sub(_private_marker, visible)
    if log_redaction is not None:
        code = _safe_log_id(extra_code, _id_limit(os.environ), default="")
        safe_tokens = frozenset({code}) if code else frozenset()
        clean = log_redaction.redact_log_text(clean, extra_safe_tokens=safe_tokens)
    return " ".join(clean.translate(_LITERAL_TRANSLATION).split())


def scrub_refusal_text(text: str, *, extra_code: str = "") -> str:
    """Маскирует секреты в ограниченном входе до усечения для журнала."""
    return _scrub_scanned(_scan_prefix(text, _scan_limit(os.environ)), extra_code)


def _attribution_fields(attr: AttemptAttribution, id_cap: int) -> tuple[str, ...]:
    return (
        f" backend={_safe_log_id(attr.backend, id_cap)}",
        f" model={_safe_log_id(attr.model, id_cap)}",
        f" request_id={_safe_log_id(attr.request_id, id_cap, default='none')}",
        f" slot_ref={sanitize_slot_ref(attr.slot_ref)}",
    )


def _fit_suffix(fields: tuple[str, ...], reset: str, budget: int) -> str:
    # Поля ASCII, поэтому длина строки равна её размеру в байтах.
    if len(reset) > budget:
        reset = ""
    remaining = budget - len(reset)
    kept: list[str] = []
    for field in fields:
        if len(field) <= remaining:
            kept.append(field)
            remaining -= len(field)
    return "".join(kept) + reset


def format_precommit_refusal_line(
    *,
    status: int,
    code: str,
    exc_class: str,
    raw_reason: str,
    attribution: AttemptAttribution | None = None,
    extra_body: str = "",
    environ: Mapping[str, str] | None = None,
    max_reason_chars: int | None = None,
    max_line_bytes: int | None = None,
) -> str:
    """Сохраняет обязательный префикс даже при бюджете меньше самого префикса."""
    env = os.environ if environ is None else environ
    scan_cap = _scan_limit(env)
    combined = f"{raw_reason[:scan_cap + 1]} {extra_body[:scan_cap]}"
    clock, zone = extract_reset_pair(_scan_prefix(combined, scan_cap))
    reset = f" reset_clock={clock} reset_tz={zone}" if clock and zone else ""
    id_cap = _id_limit(env)
    safe_code = _safe_log_id(code, id_cap)
    prefix = (
        f"resident_precommit_refusal status={int(status)} code={safe_code} "
        f"exc_class={_safe_log_id(exc_class, id_cap)} reason="
    )
    line_cap = _line_limit(env) if max_line_bytes is None else max_line_bytes
    available = line_cap - len(prefix) - len("''")
    fields = _attribution_fields(attribution or AttemptAttribution(), id_cap)
    suffix = _fit_suffix(fields, reset, available)
    reason_cap = _reason_limit(env)
    if reason_cap and max_reason_chars is not None:
        reason_cap = max(0, max_reason_chars)
    reason = ""
    if reason_cap and available > len(suffix):
        clean = _scrub_scanned(_scan_prefix(raw_reason, scan_cap), safe_code)
        reason = _clip_utf8(clean[:reason_cap], available - len(suffix)).rstrip()
    return f"{prefix}'{reason}'{suffix}"


def emit_safe_log(log_fn: Callable[..., object] | None, line: str) -> None:
    """Передаёт проценты как данные, а не как строку форматирования."""
    if log_fn is None:
        return
    try:
        params = inspect.signature(log_fn).parameters.values()
    except (TypeError, ValueError):
        _ = log_fn(line)
        return
    if any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in params):
        _ = log_fn("%s", line)
    else:
        _ = log_fn(line)


def format_gate_refusal_fields(
    *,
    backend: str | None,
    model: str | None,
    request_id: str | None,
    state: str = "",
    detail: str = "",
) -> str:
    """Формирует агрегатные поля отказа без атрибуции слота."""
    env = os.environ
    id_cap = _id_limit(env)
    fields = (
        f"backend={_safe_log_id(backend, id_cap)} model={_safe_log_id(model, id_cap)} "
        f"request_id={_safe_log_id(request_id, id_cap, default='none')}"
    )
    if state:
        fields += f" state={_safe_log_id(state, id_cap)}"
    reason_cap = _reason_limit(env)
    available = _line_limit(env) - len(fields) - len(" detail=''")
    if detail and reason_cap and available > 0:
        clean = _clip_utf8(scrub_refusal_text(detail)[:reason_cap], available).rstrip()
        if clean:
            fields += f" detail='{clean}'"
    return fields
