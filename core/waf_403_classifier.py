"""Fail-closed классификатор HTTP 403: Cloudflare/WAF против аккаунтного отказа вендора."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Final

# Единый лимит захвата и анализа тела ошибки (4096 B, согласован с
# MAX_REFUSAL_ERROR_WIRE_BYTES / BRIDGE_ERROR_CLASSIFY_MAX_CHARS / BRIDGE_TELEMETRY_USAGE_TAIL_BYTES).
MAX_ERROR_BODY_BYTES: Final[int] = 4096
MAX_ERROR_BODY_ENV: Final[str] = "BRIDGE_WAF_403_MAX_BODY_BYTES"

OUTCOME_SCOPE_ACCOUNT: Final[str] = "ACCOUNT"
OUTCOME_SCOPE_TRANSIENT: Final[str] = "TRANSIENT"
REASON_HTTP_403: Final[str] = "http_403"
REASON_HTTP_403_WAF: Final[str] = "http_403_waf"

_ACCOUNT_403: Final[tuple[bool, str, str]] = (False, OUTCOME_SCOPE_ACCOUNT, REASON_HTTP_403)
_WAF_403: Final[tuple[bool, str, str]] = (False, OUTCOME_SCOPE_TRANSIENT, REASON_HTTP_403_WAF)

_WAF_MARKERS: Final[tuple[str, ...]] = (
    "error code: 1010",
    "<html",
    "<!doctype html",
    "cf-ray",
    "just a moment",
)
_NON_JSON_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"text/plain", "text/html"})
_HEX: Final[str] = "0123456789abcdefABCDEF"
_JSON_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)
_JSON_NUM_PARTIAL_RE: Final[re.Pattern[str]] = re.compile(
    r"-?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]*)?(?:[eE][+-]?[0-9]*)?)?"
)


def max_error_body_bytes() -> int:
    """Единый лимит захвата/анализа тела ошибки (<= MAX_ERROR_BODY_BYTES = 4096 B)."""
    raw = os.environ.get(MAX_ERROR_BODY_ENV)
    if raw is None:
        return MAX_ERROR_BODY_BYTES
    try:
        value = int(raw.strip())
    except ValueError:
        return MAX_ERROR_BODY_BYTES
    return value if 0 < value <= MAX_ERROR_BODY_BYTES else MAX_ERROR_BODY_BYTES


def capture_error_body(raw: object) -> bytes | None:
    """Ограничивает сырое тело ошибки единым лимитом `max_error_body_bytes()`."""
    return bytes(raw[: max_error_body_bytes()]) if isinstance(raw, (bytes, bytearray)) else None


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _scan_escape(text: str, pos: int) -> tuple[int, str]:
    if pos >= len(text):
        return pos, "incomplete"
    esc = text[pos]
    if esc in '"\\/bfnrt':
        return pos + 1, "ok"
    if esc != "u":
        return pos, "invalid"
    chunk = text[pos + 1 : pos + 5]
    if not all(ch in _HEX for ch in chunk):
        return pos, "invalid"
    return (pos + 5, "ok") if len(chunk) == 4 else (len(text), "incomplete")


def _scan_string(text: str, pos: int) -> tuple[int, str]:
    n, i = len(text), pos + 1
    while i < n:
        ch = text[i]
        if ch == '"':
            return i + 1, "ok"
        if ch == "\\":
            i, status = _scan_escape(text, i + 1)
            if status != "ok":
                return i, status
            continue
        if ord(ch) < 0x20:
            return i, "invalid"
        i += 1
    return n, "incomplete"


def _scan_number(text: str, pos: int) -> tuple[int, str]:
    match = _JSON_NUM_RE.match(text, pos)
    if match is not None:
        end = match.end()
        if end < len(text) and text[end] in ".eE":
            tail = _JSON_NUM_PARTIAL_RE.match(text, pos)
            ok = tail is not None and tail.end() == len(text)
            return (len(text), "incomplete") if ok else (end, "invalid")
        return end, "ok"
    tail = _JSON_NUM_PARTIAL_RE.match(text, pos)
    if tail is not None and tail.end() == len(text) and tail.end() > pos:
        return len(text), "incomplete"
    return pos, "invalid"


def _scan_literal(text: str, pos: int, word: str) -> tuple[int, str]:
    if text.startswith(word, pos):
        return pos + len(word), "ok"
    return (len(text), "incomplete") if word.startswith(text[pos:]) else (pos, "invalid")


def _scan_scalar(text: str, pos: int) -> tuple[int, str]:
    ch = text[pos]
    if ch == '"':
        return _scan_string(text, pos)
    if ch == "t":
        return _scan_literal(text, pos, "true")
    if ch == "f":
        return _scan_literal(text, pos, "false")
    if ch == "n":
        return _scan_literal(text, pos, "null")
    return _scan_number(text, pos)


def _step_after_val(ch: str, stack: list[str]) -> str | None:
    if not stack:
        return None
    closing = "]" if stack[-1] == "[" else "}"
    if ch == closing:
        stack.pop()
        return "after_val"
    if ch == ",":
        return "val" if stack[-1] == "[" else "obj_key"
    return None


def _step_object(text: str, pos: int, expect: str, stack: list[str]) -> tuple[int, str, str]:
    ch = text[pos]
    if expect == "obj_colon":
        return (pos + 1, "val", "ok") if ch == ":" else (pos, expect, "invalid")
    if expect == "obj_first" and ch == "}":
        stack.pop()
        return pos + 1, "after_val", "ok"
    if ch == '"':
        nxt_pos, status = _scan_string(text, pos)
        return nxt_pos, "obj_colon", status
    return pos, expect, "invalid"


def _step_value(text: str, pos: int, expect: str, stack: list[str]) -> tuple[int, str, str]:
    ch = text[pos]
    if expect == "arr_first" and ch == "]":
        stack.pop()
        return pos + 1, "after_val", "ok"
    if ch in "{[":
        stack.append(ch)
        return pos + 1, ("obj_first" if ch == "{" else "arr_first"), "ok"
    nxt_pos, status = _scan_scalar(text, pos)
    return nxt_pos, "after_val", status


def _json_status(text: str) -> str:
    """Итеративная проверка RFC 8259 JSON без stdlib json и без рекурсии."""
    n, pos, expect = len(text), 0, "val"
    stack: list[str] = []
    while True:
        pos = _skip_ws(text, pos)
        if pos >= n:
            return "valid" if expect == "after_val" and not stack else "incomplete"
        if expect == "after_val":
            nxt = _step_after_val(text[pos], stack)
            if nxt is None:
                return "invalid"
            pos, expect = pos + 1, nxt
            continue
        step = _step_object if expect in ("obj_first", "obj_key", "obj_colon") else _step_value
        pos, expect, status = step(text, pos, expect, stack)
        if status != "ok":
            return status


def _is_json_media_type(media_type: str) -> bool:
    return media_type == "application/json" or media_type.endswith("+json")


def _is_account_json_payload(text: str, truncated: bool) -> bool:
    status = _json_status(text)
    return status == "valid" or (status == "incomplete" and (truncated or text[0] in "{["))


def classify_http_403(content_type: str | None, body: bytes | None) -> tuple[bool, str, str]:
    """Классифицирует HTTP 403 для пула: не-JSON WAF -> TRANSIENT, иначе -> ACCOUNT."""
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if _is_json_media_type(media_type) or not body:
        return _ACCOUNT_403
    limit = max_error_body_bytes()
    text = body[:limit].decode("utf-8", errors="replace").strip()
    if not text or _is_account_json_payload(text, len(body) >= limit):
        return _ACCOUNT_403
    lower = text.lower()
    if any(marker in lower for marker in _WAF_MARKERS) or media_type in _NON_JSON_CONTENT_TYPES:
        return _WAF_403
    return _ACCOUNT_403


def _header_value(headers: object, target_name: str) -> str | None:
    if isinstance(headers, Mapping):
        items: Iterable[object] = headers.items()
    elif isinstance(headers, Iterable) and not isinstance(headers, (str, bytes)):
        items = headers
    else:
        return None
    for pair in items:
        if isinstance(pair, tuple) and len(pair) == 2 and str(pair[0]).lower() == target_name:
            return str(pair[1])
    return None


def extract_runtime_http_meta(runtime: object) -> tuple[int | None, str | None, str | None, bytes | None]:
    """Извлекает (status, retry_after, content_type, body) из _RequestRuntime."""
    response = getattr(runtime, "response", None)
    status = getattr(response, "status", None) if response is not None else None
    if not isinstance(status, int):
        return None, None, None, None
    getheader = getattr(response, "getheader", None)
    retry = getheader("Retry-After") if callable(getheader) else None
    content_type = getattr(runtime, "error_content_type", None)
    if content_type is None and callable(getheader):
        content_type = getheader("Content-Type")
    return (
        status,
        retry if isinstance(retry, str) else None,
        content_type if isinstance(content_type, str) else None,
        capture_error_body(getattr(runtime, "error_body", None)),
    )


def extract_exception_http_meta(exc: BaseException) -> tuple[int | None, str | None, str | None, bytes | None]:
    """Извлекает (status, retry_after, content_type, body) из HTTP-исключения/RouteRefusal."""
    status = getattr(exc, "status", None)
    if not isinstance(status, int):
        status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        return None, None, None, None
    headers = getattr(exc, "headers", None) or getattr(exc, "response_headers", ())
    raw_body = getattr(exc, "body", None)
    if raw_body is None:
        raw_body = getattr(exc, "response_body", None)
    return status, _header_value(headers, "retry-after"), _header_value(headers, "content-type"), capture_error_body(raw_body)
