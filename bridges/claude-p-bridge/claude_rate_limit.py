"""Pure quota parsing for the CLI result envelope."""
from __future__ import annotations

import math
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from core.quota_reset_date import parse_date_reset_seconds
    from core.sq_policy import DEFAULT_QUOTA_CEILING_MAX_S
except ModuleNotFoundError as exc:
    if exc.name != "core":
        raise
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from core.quota_reset_date import parse_date_reset_seconds
    from core.sq_policy import DEFAULT_QUOTA_CEILING_MAX_S


RESETS_AT_SKEW_S = 5


@dataclass(frozen=True, slots=True)
class RateLimitInfo:
    code: str
    retry_after_s: int
    resets_at_epoch: float | None
    message: str
    rate_limit_type: str = ""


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
    if reset is None:
        deltas = parse_date_reset_seconds(message, now, cooldown_max_s=DEFAULT_QUOTA_CEILING_MAX_S)
        longest = max((d for d in deltas if math.isfinite(d) and d > 0.0), default=None)
        if longest is not None:
            delta = min(DEFAULT_QUOTA_CEILING_MAX_S, longest)
            reset = now + delta
            retry = math.ceil(delta)
    return RateLimitInfo(code, retry, reset, message, str(info.get("rateLimitType") or ""))


def rate_limit_error_body(out: Mapping[str, Any]) -> dict[str, Any] | None:
    info = parse_claude_rate_limit(out)
    if info is None:
        return None
    body: dict[str, Any] = {
        "message": info.message[:500], "type": "rate_limit_error", "code": 429,
        "upstream_code": info.code, "retry_after_s": info.retry_after_s or 1,
    }
    if info.resets_at_epoch is not None:
        epoch = int(info.resets_at_epoch)
        body.update(resets_at_epoch=epoch, expires_at=epoch + RESETS_AT_SKEW_S, source="provider_resets_at")
    if info.rate_limit_type:
        body["rate_limit_type"] = info.rate_limit_type
    return body


def error_headers(error: Mapping[str, Any]) -> dict[str, str] | None:
    retry = error.get("retry_after_s")
    if not isinstance(retry, bool) and isinstance(retry, (int, float)) and math.isfinite(retry) and retry > 0:
        return {"Retry-After": str(math.ceil(retry))}
    return {"Retry-After": "1"} if error.get("code") in (429, 503) else None
