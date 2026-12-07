"""Pure, trust-bounded projection of transport refusals."""
from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True, slots=True)
class RefusalErrorView:
    status_code: int
    error_code: str
    error_message: str
    scope: str
    retry_after_s: float | None
    local_trusted: bool


def is_loopback_base_url(base_url: str | None) -> bool:
    try:
        return urlparse(base_url).hostname in {"127.0.0.1", "localhost", "::1"} if base_url else False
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
    try:
        payload = json.loads(getattr(error, "response_body", b""))
        node = payload.get("error") if isinstance(payload, dict) else None
        return node if isinstance(node, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def extract_refusal_error_view(error: object, *, local_trusted: bool = False) -> RefusalErrorView:
    """Extract wire metadata; only the transport owner may mark a local source."""
    node = _body(error)
    raw_headers = getattr(error, "response_headers", ()) or ()
    pairs = raw_headers.items() if isinstance(raw_headers, Mapping) else raw_headers
    headers = {str(k).lower(): str(v) for k, v in pairs}
    retry = _seconds(headers.get("retry-after"))
    if retry is None:
        retry = _seconds(node.get("retry_after_s"))
    return RefusalErrorView(
        int(getattr(error, "status_code", 0) or 0),
        str(getattr(error, "error_code", "") or node.get("code") or node.get("type") or ""),
        str(node.get("message") or ""),
        headers.get("x-bridge-error-scope", "").strip().lower(), retry,
        local_trusted or getattr(error, "local_trusted", False) is True,
    )
