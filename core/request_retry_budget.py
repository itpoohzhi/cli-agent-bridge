"""Shared process budget admission with optional bounded cold-start borrowing."""
from __future__ import annotations

import os
from typing import Any

from core.retry_control import MAX_RETRY_RATIO, MAX_TOTAL_ATTEMPTS_LIMIT, RetryReservation, RetryTokenBucket, validate_retry_sizing
from core.route_health_policy import RetryBudgetConfig
from core.runtime_env import NumSpec, parse_number


def begin_retry_request(runtime: Any, config: RetryBudgetConfig, eligible_routes: int, *, allow_borrow: bool = False) -> RetryReservation:
    prefix, env = "BRIDGE_TRANSPORT_RETRY_BUCKET_", os.environ
    capacity = parse_number(env, NumSpec((prefix + "CAPACITY",), 100, 1, float("inf")))
    ratio = parse_number(env, NumSpec((prefix + "RATIO",), MAX_RETRY_RATIO, 0, float("inf")))
    with runtime.lock:
        sizing = validate_retry_sizing({"capacity": capacity, "retry_ratio": ratio, "max_total_attempts": min(config.max_attempts, MAX_TOTAL_ATTEMPTS_LIMIT)})
        if runtime.bucket is not None and sizing != runtime.sizing and allow_borrow:
            runtime.bucket.reconfigure(sizing)
            runtime.sizing = sizing
        if runtime.bucket is None or sizing != runtime.sizing:
            runtime.bucket, runtime.sizing = RetryTokenBucket(sizing), sizing
        runtime.bucket.admit_primary()
        return runtime.bucket.reserve(eligible_routes, allow_borrow=allow_borrow)
