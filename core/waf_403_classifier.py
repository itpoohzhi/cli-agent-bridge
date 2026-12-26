"""Fail-closed классификатор HTTP 403: Cloudflare/WAF против аккаунтного отказа вендора."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Final

MAX_ERROR_BODY_BYTES: Final[int] = 4096
_WAF_MARKERS: Final[tuple[str, ...]] = ("error code: 1010", "<html", "<!doctype html", "cf-ray", "just a moment")
_NON_JSON_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"text/plain", "text/html"})


def _is_json_object(text: str) -> bool:
    if not text.startswith("{"):
        return False
    try:
        return isinstance(json.loads(text), dict)
    except (ValueError, TypeError):
        return False


def classify_http_403(content_type: str | None, body: bytes | None) -> tuple[bool, str, str]:
    """Классифицирует HTTP 403 для пула: не-JSON WAF -> TRANSIENT, иначе -> ACCOUNT."""
    if not body:
        return False, "ACCOUNT", "http_403"
    text = body[:MAX_ERROR_BODY_BYTES].decode("utf-8", errors="replace").strip()
    if not text or _is_json_object(text):
        return False, "ACCOUNT", "http_403"
    lower = text.lower()
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if any(marker in lower for marker in _WAF_MARKERS) or media_type in _NON_JSON_CONTENT_TYPES:
        return False, "TRANSIENT", "http_403_waf"
    return False, "ACCOUNT", "http_403"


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


def _bounded_bytes(raw: object) -> bytes | None:
    return bytes(raw[:MAX_ERROR_BODY_BYTES]) if isinstance(raw, (bytes, bytearray)) else None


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
        _bounded_bytes(getattr(runtime, "error_body", None)),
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
    return status, _header_value(headers, "retry-after"), _header_value(headers, "content-type"), _bounded_bytes(raw_body)
