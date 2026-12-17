"""Проекция метаданных транспортных отказов с ограничением доверия и размера."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from core.log_redaction import redact_log_text

MAX_REFUSAL_BODY_PARSE_BYTES = 65536
MAX_REFUSAL_ERROR_WIRE_BYTES = 4096
MAX_REFUSAL_FIELD_BYTES = 256

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


@dataclass(frozen=True, slots=True)
class RefusalErrorView:
    """Доверенно-ограниченная проекция метаданных отказа."""

    status_code: int
    error_code: str
    error_message: str
    scope: str
    retry_after_s: float | None
    local_trusted: bool
    error_type: str = ""
    precommit_proven: bool = False


def is_loopback_base_url(base_url: str | None) -> bool:
    """Проверяет, является ли адрес локальным loopback-источником."""
    try:
        if not base_url:
            return False
        return urlparse(base_url).hostname in {"127.0.0.1", "localhost", "::1"}
    except ValueError:
        return False


def _seconds(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _body(error: object) -> Mapping[str, Any]:
    raw = getattr(error, "response_body", b"")
    try:
        if isinstance(raw, (bytes, bytearray)):
            if not raw or len(raw) > MAX_REFUSAL_BODY_PARSE_BYTES:
                return {}
        elif isinstance(raw, str):
            if not raw or len(raw) > MAX_REFUSAL_BODY_PARSE_BYTES:
                return {}
            if len(raw.encode("utf-8")) > MAX_REFUSAL_BODY_PARSE_BYTES:
                return {}
        else:
            return {}
        payload = json.loads(raw)
        node = payload.get("error") if isinstance(payload, dict) else None
        return node if isinstance(node, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def _clean_text(raw: object) -> str:
    if raw is None:
        return ""
    text = _CONTROL_CHARS_RE.sub(" ", str(raw)[:MAX_REFUSAL_BODY_PARSE_BYTES]).strip()
    redacted = redact_log_text(text)
    return _CONTROL_CHARS_RE.sub(" ", redacted).strip()


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "…") -> str:
    if max_bytes <= 0 or not text:
        return ""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        return suffix_bytes[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - len(suffix_bytes)
    prefix = text.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return f"{prefix}{suffix}"


def _wire_size(message: str, error_type: str, error_code: str) -> int:
    envelope = {"error": {"message": message, "type": error_type, "code": error_code}}
    return len(json.dumps(envelope).encode("utf-8"))


def _fit_wire_message(message: str, error_type: str, error_code: str) -> str:
    if _wire_size(message, error_type, error_code) <= MAX_REFUSAL_ERROR_WIRE_BYTES:
        return message
    if _wire_size("", error_type, error_code) >= MAX_REFUSAL_ERROR_WIRE_BYTES:
        return ""
    lo = 0
    hi = len(message) - 1
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = f"{message[:mid]}…"
        if (
            _wire_size(candidate, error_type, error_code)
            <= MAX_REFUSAL_ERROR_WIRE_BYTES
        ):
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _precommit_proven(node: Mapping[str, Any], *, local_trusted: bool) -> bool:
    """Доказанный pre-commit `x_lossless_failure`: только доверенный loopback и нулевая доставка.

    Внешний провайдер не может подделать это доказательство: `local_trusted` ставит
    исключительно владелец транспорта (`core.refusal_policy.transport_refusal`) по
    loopback-адресу апстрима, никогда по содержимому тела ответа.
    """
    if local_trusted is not True:
        return False
    failure = node.get("x_lossless_failure")
    if not isinstance(failure, dict):
        return False
    out_bytes, chunks = failure.get("out_bytes"), failure.get("chunks_delivered")
    return (
        failure.get("pre_commit") is True
        and type(out_bytes) is int
        and out_bytes == 0
        and type(chunks) is int
        and chunks == 0
    )


def extract_refusal_error_view(
    error: object, *, local_trusted: bool = False
) -> RefusalErrorView:
    """Извлекает wire-метаданные; только владелец транспорта помечает локальный источник."""
    node = _body(error)
    raw_headers = getattr(error, "response_headers", ()) or ()
    pairs = raw_headers.items() if isinstance(raw_headers, Mapping) else raw_headers
    headers = {str(k).lower(): str(v) for k, v in pairs}
    retry = _seconds(headers.get("retry-after"))
    if retry is None:
        retry = _seconds(node.get("retry_after_s"))
    raw_code: object = (
        getattr(error, "error_code", "") or node.get("code") or node.get("type") or ""
    )
    raw_type: object = getattr(error, "error_type", "") or node.get("type") or ""
    raw_message: object = node.get("message") or ""
    error_code = _truncate_utf8(_clean_text(raw_code), MAX_REFUSAL_FIELD_BYTES)
    error_type = _truncate_utf8(_clean_text(raw_type), MAX_REFUSAL_FIELD_BYTES)
    error_message = _fit_wire_message(_clean_text(raw_message), error_type, error_code)
    local_trusted_resolved = (
        local_trusted or getattr(error, "local_trusted", False) is True
    )
    return RefusalErrorView(
        int(getattr(error, "status_code", 0) or 0),
        error_code,
        error_message,
        headers.get("x-bridge-error-scope", "").strip().lower(),
        retry,
        local_trusted_resolved,
        error_type,
        _precommit_proven(node, local_trusted=local_trusted_resolved),
    )
