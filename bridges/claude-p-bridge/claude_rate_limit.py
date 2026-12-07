"""Pure quota parsing for the CLI result envelope."""
from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class RateLimitInfo:
    code: str
    retry_after_s: int
    resets_at_epoch: float | None
    message: str


def _reset_epoch(raw: object) -> float | None:
    try:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw) / 1000.0 if raw > 1e12 else float(raw)
        elif isinstance(raw, str):
            value = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        else:
            return None
        return value if math.isfinite(value) else None
    except (ValueError, OverflowError, OSError):
        return None


def parse_claude_rate_limit(out: Mapping[str, Any], *, now_epoch: float | None = None) -> RateLimitInfo | None:
    res = out.get("result") or {}
    if not isinstance(res, Mapping):
        return None
    params = res.get("api_error_params")
    info = params.get("rate_limit_info") if isinstance(params, Mapping) else None
    info = info if isinstance(info, Mapping) else {}
    code = str(res.get("api_error") or "")
    if not (res.get("is_error") is True or info):
        return None
    if not (res.get("api_error_status") == 429 or code in {
        "usage_limit_reached", "rate_limit_exceeded", "overloaded",
    } or info.get("status") == "rejected"):
        return None
    reset = _reset_epoch(info.get("resetsAt"))
    now = time.time() if now_epoch is None else now_epoch
    retry = math.ceil(reset - now) if reset is not None and reset > now else 0
    message = str(res.get("result") or out.get("err") or code or "upstream rate limit")
    if "<tool_call" in message:
        message = "upstream rate limit"
    return RateLimitInfo(code, retry, reset, message)


def rate_limit_error_body(out: Mapping[str, Any]) -> dict[str, Any] | None:
    info = parse_claude_rate_limit(out)
    if info is None:
        return None
    return {"message": info.message[:500], "type": "rate_limit_error", "code": 429,
            "upstream_code": info.code, **({"retry_after_s": info.retry_after_s} if info.retry_after_s > 0 else {})}


def error_headers(error: Mapping[str, Any]) -> dict[str, str] | None:
    retry = error.get("retry_after_s")
    if not isinstance(retry, bool) and isinstance(retry, (int, float)) and math.isfinite(retry) and retry > 0:
        return {"Retry-After": str(math.ceil(retry))}
    return {"Retry-After": "1"} if error.get("code") == 503 else None
