from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, cast

MAX_RETRY_AFTER_WIRE_S: Final[int] = 999_999_999
QUOTA_INFO_TOKENS: Final[frozenset[str]] = frozenset({"usage_limit_exceeded", "session_budget_exceeded"})

TEXT_MARKERS = (
    "429", "too many requests", "rate limit", "rate_limit", "rate_limited",
    "quota", "usage limit", "usage_limit", "limit reached", "billing",
    "ratelimitexceeded", "usagelimitexceeded", "sessionbudgetexceeded",
    "rate_limit_exceeded", "usage_limit_exceeded", "session_budget_exceeded",
)
_QUOTA_TEXT_MARKERS = (
    "insufficient_quota", "insufficient quota", "quota", "usage limit", "usage_limit",
    "limit reached", "billing", "usagelimitexceeded", "sessionbudgetexceeded",
    "usage_limit_exceeded", "session_budget_exceeded", "session_budget",
    "5-hour limit", "weekly limit", "hit your",
)
_TRANSIENT_TEXT_MARKERS = ("retry-after", "retry_after", "too many requests", "temporarily", "overloaded")
_EXPLICIT_429_MARKERS = ("429", "too many requests", "rate limit", "rate_limit", "rate_limited")
_OVERLOAD_TOKENS = frozenset({
    "server_overloaded",
    "server_is_overloaded",
    "flex_unavailable",
    "policy_capacity_unavailable",
    "model_capacity_exceeded",
    "capacity_exceeded",
    "overloaded",
    "overloaded_error",
})
_OVERLOAD_TEXT_MARKERS = (
    "selected model is at capacity",
    "model is at capacity",
    "at capacity",
    "server_is_overloaded",
    "server is overloaded",
    "server overloaded",
    "server_overloaded",
    "serveroverloaded",
    "policy_capacity_unavailable",
    "policycapacityunavailable",
    "flex_unavailable",
    "flexunavailable",
    "overloaded_error",
)
_RETRY_VALUE_RE = re.compile(r"\bretry[-_ ]after\s*[:=]\s*([^\r\n]+)$", re.IGNORECASE)
_TRY_AGAIN_RE = re.compile(r"\btry again in (?<![0-9.+_-])([1-9][0-9]{0,8})\s*(?:s|sec|secs|seconds)(?=$|\s|[.!?](?:\s|$))", re.IGNORECASE)
_RES429_RE = re.compile(r"\[res429 info=(?P<info>[a-z0-9_]+) http=(?P<http>[0-9]{3}|none) q=(?P<quota>[01]) retry_after=(?P<retry>[1-9][0-9]{0,8}|none) ev=(?P<ev>wire|text)\]", re.IGNORECASE)
_RESHTTP_RE = re.compile(r"\[reshttp status=(?P<status>[45][0-9]{2})(?: retry_after=(?P<retry>[1-9][0-9]{0,8}))?\]", re.IGNORECASE)
_MARKER_PREFIX_RE = re.compile(r"\[res(?:429|http)\b", re.IGNORECASE)

@dataclass(frozen=True, slots=True)
class RateLimitSignal:
    is_rate_limit: bool
    info_token: str = "unknown"
    http_status: int | None = None
    quota: bool = False
    retry_after_s: int | None = None
    evidence: Literal["wire", "text"] = "text"
    is_overload: bool = False

def _as_map(value: object) -> Mapping[str, object] | None:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None

def normalize_info_token(raw: object) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "_", raw.strip()) if isinstance(raw, str) else ""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text).lower().strip("_") or "unknown"

def strip_internal_markers(text: str) -> str:
    while True:
        cur = _RESHTTP_RE.sub("", _RES429_RE.sub("", text))
        if cur != text:
            text = cur
            continue
        cur = _MARKER_PREFIX_RE.sub("", text)
        if cur == text:
            return cur
        text = cur

def render_marker(sig: RateLimitSignal) -> str:
    status = str(sig.http_status) if sig.http_status is not None else "none"
    retry = str(sig.retry_after_s) if sig.retry_after_s is not None else "none"
    return f"[res429 info={normalize_info_token(sig.info_token)} http={status} q={int(sig.quota)} retry_after={retry} ev={sig.evidence}]"

def parse_marker(text: str) -> RateLimitSignal | None:
    match = _RES429_RE.search(text)
    if match is None:
        return None
    http = None if match.group("http").lower() == "none" else int(match.group("http"))
    retry = parse_retry_after(match.group("retry"), max_s=MAX_RETRY_AFTER_WIRE_S)
    evidence = cast(Literal["wire", "text"], match.group("ev").lower())
    return RateLimitSignal(True, normalize_info_token(match.group("info")), http, match.group("quota") == "1", retry, evidence)

def render_non_429_marker(http_status: int, *, retry_after_s: int | None = None) -> str:
    if not 400 <= http_status <= 599 or http_status == 429:
        raise ValueError("reshttp requires an explicit non-429 HTTP error status")
    retry = parse_retry_after(retry_after_s, max_s=MAX_RETRY_AFTER_WIRE_S) if retry_after_s is not None else None
    if retry is not None:
        return f"[reshttp status={http_status} retry_after={retry}]"
    return f"[reshttp status={http_status}]"

def parse_non_429_http_status(text: str) -> int | None:
    for match in _RESHTTP_RE.finditer(text):
        status = int(match.group("status"))
        if status != 429:
            return status
    return None

def has_non_429_http_marker(text: str) -> bool:
    return parse_non_429_http_status(text) is not None

def parse_retry_after(raw: object, *, max_s: int) -> int | None:
    cap = min(max_s, MAX_RETRY_AFTER_WIRE_S)
    if cap < 1:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if 1 <= raw <= cap else None
    if isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,8}", raw):
        value = int(raw)
        return value if 1 <= value <= cap else None
    return None

def text_is_rate_limit(lower_text: str) -> bool:
    if parse_marker(lower_text) is not None:
        return True
    if has_non_429_http_marker(lower_text):
        return False
    return any(marker in lower_text for marker in TEXT_MARKERS)

def text_is_overload(lower_text: str) -> bool:
    if parse_marker(lower_text) is not None:
        return False
    http_status = parse_non_429_http_status(lower_text)
    if http_status is not None:
        return http_status == 503
    return any(marker in lower_text for marker in _OVERLOAD_TEXT_MARKERS)

def _headers_retry(headers: object, *, max_s: int) -> int | None:
    mapping = _as_map(headers)
    if mapping is None:
        return None
    for key, value in mapping.items():
        if isinstance(key, str) and key.lower() == "retry-after":
            return parse_retry_after(value, max_s=max_s)
    return None

def _details_map(raw: object) -> Mapping[str, object] | None:
    direct = _as_map(raw)
    if direct is not None:
        return direct
    if not isinstance(raw, str):
        return None
    try:
        decoded: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return _as_map(decoded)

def _structured_retry(raw: object, *, max_s: int) -> int | None:
    details = _details_map(raw)
    if details is None:
        return None
    for key in ("retry_after", "retryAfter", "retry_after_s", "retryAfterSeconds"):
        if key in details:
            value = parse_retry_after(details[key], max_s=max_s)
            if value is not None:
                return value
    return _headers_retry(details.get("headers"), max_s=max_s)

def _plain_retry(text: str, *, max_s: int) -> int | None:
    key = re.search(r"\bretry[-_ ]after", text, re.IGNORECASE)
    if key is not None and ("\r" in text[key.end():] or "\n" in text[key.end():]):
        return None
    match = _RETRY_VALUE_RE.search(text)
    if match is not None:
        return parse_retry_after(match.group(1), max_s=max_s)
    if "\r" not in text and "\n" not in text and (match := _TRY_AGAIN_RE.search(text)) is not None:
        return parse_retry_after(match.group(1), max_s=max_s)
    return None

def _message(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    return value if isinstance(value, str) else ""

def _marker_retry(texts: tuple[str, ...], *, max_s: int) -> int | None:
    for text in texts:
        sig = parse_marker(text)
        if sig is not None and sig.retry_after_s is not None:
            return parse_retry_after(sig.retry_after_s, max_s=max_s)
        match = _RESHTTP_RE.search(text)
        if match is not None and match.group("retry") is not None:
            return parse_retry_after(match.group("retry"), max_s=max_s)
    return None


def _mapping_retry(mapping: Mapping[str, object], *, max_s: int) -> int | None:
    value = _headers_retry(mapping.get("headers"), max_s=max_s)
    return value if value is not None else _structured_retry(mapping.get("additionalDetails"), max_s=max_s)


def extract_retry_after(err: object, *, max_s: int, allow_marker: bool = True) -> int | None:
    mapping = _as_map(err)
    message = _message(mapping, "message") if mapping is not None else (err if isinstance(err, str) else "")
    details = _message(mapping, "additionalDetails") if mapping is not None else ""
    structured_details = mapping is not None and _details_map(mapping.get("additionalDetails")) is not None
    if mapping is not None and (value := _mapping_retry(mapping, max_s=max_s)) is not None:
        return value
    for raw_text in (message,) if structured_details else (details, message):
        text = raw_text if allow_marker else strip_internal_markers(raw_text)
        if (value := _plain_retry(text, max_s=max_s)) is not None:
            return value
    return _marker_retry((message, details), max_s=max_s) if allow_marker else None

def _info_token(info: object) -> str:
    if isinstance(info, str):
        return normalize_info_token(info)
    mapping = _as_map(info)
    return normalize_info_token(next(iter(mapping))) if mapping else "unknown"

def _http_status(info: object) -> int | None:
    mapping = _as_map(info)
    if mapping is None:
        return None
    direct = mapping.get("httpStatusCode")
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct
    for value in mapping.values():
        nested = _as_map(value)
        code = nested.get("httpStatusCode") if nested is not None else None
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None

def _quota_text(lower_text: str) -> bool:
    return any(marker in lower_text for marker in _QUOTA_TEXT_MARKERS)

def _classify_wire(token: str, status: int | None, clean: str, retry: int | None) -> RateLimitSignal:
    if status == 429:
        quota = token in QUOTA_INFO_TOKENS or _quota_text(clean)
        return RateLimitSignal(True, token, 429, quota, retry, "wire")
    if status is not None and 400 <= status <= 599:
        return RateLimitSignal(False, token, status, False, retry, "wire", is_overload=status == 503 or token in _OVERLOAD_TOKENS)
    if token in QUOTA_INFO_TOKENS:
        return RateLimitSignal(True, token, None, True, retry, "wire")
    if token == "rate_limit_exceeded":
        return RateLimitSignal(True, token, None, False, retry, "wire")
    if token in _OVERLOAD_TOKENS and not any(marker in clean for marker in _EXPLICIT_429_MARKERS):
        return RateLimitSignal(False, token, None, False, retry, "wire", is_overload=True)
    matched = any(marker in clean for marker in TEXT_MARKERS)
    if matched:
        return RateLimitSignal(True, token, None, _quota_text(clean), retry, "text")
    overload = any(marker in clean for marker in _OVERLOAD_TEXT_MARKERS)
    return RateLimitSignal(False, token, None, False, retry, "text", is_overload=overload)


def wire_signal(err: object, *, max_s: int) -> RateLimitSignal:
    err_map = _as_map(err)
    mapping: Mapping[str, object] = err_map if err_map is not None else {}
    info = mapping.get("codexErrorInfo")
    message = _message(mapping, "message") if err_map is not None else (err if isinstance(err, str) else "")
    details = _message(mapping, "additionalDetails") if err_map is not None else ""
    clean = strip_internal_markers(f"{message}\n{details}").lower()
    retry = extract_retry_after(err, max_s=max_s, allow_marker=False)
    return _classify_wire(_info_token(info), _http_status(info), clean, retry)

def canon_rate_limit_kind(lower_text: str) -> str:
    sig = parse_marker(lower_text)
    if sig is not None:
        if sig.quota or sig.info_token in QUOTA_INFO_TOKENS:
            return "quota_exhausted"
        if sig.info_token == "rate_limit_exceeded" or sig.retry_after_s is not None or sig.evidence == "wire":
            return "rate_limit_transient"
        return "rate_limit_unknown"
    if _quota_text(lower_text):
        return "quota_exhausted"
    if any(marker in lower_text for marker in _TRANSIENT_TEXT_MARKERS):
        return "rate_limit_transient"
    return "rate_limit_unknown"

def retry_after_headers(text: str, *, status: int, max_s: int) -> dict[str, str]:
    if status not in (429, 503):
        return {}
    value = extract_retry_after(text, max_s=max_s)
    return {"Retry-After": str(value)} if value is not None else {}
