"""Санитизированная диагностика сбоя handshake Codex standby (AD-009, RISK-004).

Классификатор принимает stderr и статус auth (core.codex_auth_metadata) и возвращает
только короткую метку-класс; сырые токены/JWT/ключи никогда не попадают в результат.
redact_secrets маскирует JWT, bearer-токены, sk-ключи и пары key=value с секретами.
"""

from __future__ import annotations

import re

__all__ = ["classify_codex_handshake_failure", "redact_secrets"]

_REDACTED = "[REDACTED]"
_VALUE = r"[^\s\x22',;}]+"
_QUOTE = r"[\x22']?"

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_BEARER_RE = re.compile(r"\b(bearer)\s+" + _VALUE, re.IGNORECASE)
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]+")
_KV_RE = re.compile(
    r"\b(?P<key>(?:(?:refresh|access|id)[_-]?)?token|refresh|access|api[_-]?key"
    r"|secret|password|authorization)" + _QUOTE + r"\s*[=:]\s*" + _QUOTE + _VALUE,
    re.IGNORECASE,
)

_MISSING_STATES = frozenset({"missing", "no_tokens"})
_UNREADABLE_STATES = frozenset({"unreadable", "malformed"})
_DEFAULT_CLASS = "handshake_failed"
_STDERR_MARKERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:auth|token|credential|login)[^\n]*\bexpired\b"
            r"|\bexpired\b[^\n]*(?:auth|token|credential|login)",
            re.IGNORECASE,
        ),
        "auth_expired",
    ),
    (
        re.compile(
            r"not\s+logged\s+in|not\s+authenticated|log\s*in\s+required", re.IGNORECASE
        ),
        "auth_missing",
    ),
    (re.compile(r"timed?\s*out|timeout", re.IGNORECASE), "handshake_timeout"),
    (
        re.compile(
            r"connection\s+(?:reset|refused|closed)|broken\s+pipe|\beof\b",
            re.IGNORECASE,
        ),
        "handshake_transport",
    ),
)


def redact_secrets(text: str) -> str:
    """Маскирует JWT, bearer-токены, sk-ключи и key=value с секретами."""
    out = _JWT_RE.sub(_REDACTED, text or "")
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", out)
    out = _API_KEY_RE.sub(_REDACTED, out)
    return _KV_RE.sub(lambda m: f"{m.group('key')}={_REDACTED}", out)


def _status_text(auth_status: object) -> str:
    """Статус auth как строка нижнего регистра (str или Enum со значением)."""
    return str(getattr(auth_status, "value", auth_status) or "").strip().lower()


def classify_codex_handshake_failure(stderr: str, auth_status: object) -> str:
    """Класс сбоя handshake: auth_expired / auth_missing / auth_unreadable либо иной.

    Статус auth из файла приоритетнее stderr; unknown не считается доказательством
    проблемы с auth, поэтому неавторизационный stderr даёт класс без префикса auth_.
    """
    state = _status_text(auth_status)
    if state == "expired":
        return "auth_expired"
    if state in _MISSING_STATES:
        return "auth_missing"
    if state in _UNREADABLE_STATES:
        return "auth_unreadable"
    text = redact_secrets(stderr)
    for pattern, label in _STDERR_MARKERS:
        if pattern.search(text):
            return label
    return _DEFAULT_CLASS
