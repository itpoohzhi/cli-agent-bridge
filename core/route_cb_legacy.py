"""Legacy-error classification, Retry-After header normalization, and 429 quota helpers."""
from __future__ import annotations

import logging
import math
import time
from typing import Any

from core.local_backpressure import is_trusted_local_backpressure
from core.quarantine_cache_sync import canonical_transport, cooldown_floor
from core.quota_classifier import _header_seconds
from core.refusal_error_view import extract_refusal_error_view
from core.route_attempts import RouteFailover, RouteRefusal


def refusal_detail(error: RouteRefusal) -> str:
    """First 4096 chars of a refusal body for lowercase marker classification."""
    raw = error.response_body
    if isinstance(raw, (bytes, bytearray)):
        return raw[:4096].decode("utf-8", errors="ignore")
    return str(raw)[:4096]


def _with_retry_after(error: RouteRefusal, retry_after_s: int) -> RouteRefusal:
    """Add or raise Retry-After header on a RouteRefusal."""
    headers = error.response_headers
    now = time.time()
    existing = (_header_seconds(v, now) or 0 for k, v in headers if k.lower() == "retry-after")
    if retry_after_s > max(existing, default=0):
        headers = tuple((k, v) for k, v in headers if k.lower() != "retry-after")
        headers += (("Retry-After", str(retry_after_s)),)
    return RouteRefusal(error.status_code, headers, error.response_body)


def apply_quota_429(error: RouteRefusal, qdec: Any, host: Any, origin_route_id: str) -> RouteRefusal:
    """Record quota cooldown in the host cache and augment the refusal with Retry-After."""
    ttl_s = max(cooldown_floor(), float(qdec.reset_s))
    if (cache := getattr(host, "_QUOTA_CB_CACHE", None)) is not None and hasattr(cache, "record_429"):
        for key in dict.fromkeys((origin_route_id, canonical_transport(origin_route_id))):
            try:
                cache.record_429(key, ttl_s=ttl_s, reason=qdec.reason)
            except OSError as exc:
                logging.getLogger(__name__).warning("Quota cache unavailable (%s)", type(exc).__name__)
    return _with_retry_after(error, math.ceil(ttl_s))


def legacy_failure_action(error: BaseException, failover: RouteFailover) -> str:
    """Classify legacy breaker action for an error: quota, slot_refusal, ignore, or route."""
    if isinstance(error, RouteRefusal):
        if is_trusted_local_backpressure(extract_refusal_error_view(error)):
            return "ignore"
        if error.status_code == 429:
            return "quota"
        if failover.opt_in and error.status_code in failover.statuses:
            return "slot_refusal"
        if 400 <= error.status_code < 500 and error.status_code not in (403, 429):
            return "ignore"
    return "route"
