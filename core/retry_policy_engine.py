"""Single retry-policy facade for request retries (OpenCode Go and other routes).

All retryable HTTP statuses, retry-after caps and rollback flags come from
settings.  Defaults are grounded in the measured OpenCode Go funnel:
429 (126), 502 (19), 504 (18), 503 (6).  Permanent 4xx answers stay outside
the retryable allow-list even if an operator puts them in the setting.
"""
from __future__ import annotations

import math
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from core.quota_classifier import QuotaRules
from core.refusal_dispatch_policy import AttemptErrorAction, classify_attempt_error
from core.resilience import RetryPolicy
from core.retry_control import RouteCandidate
from core.route_attempts import RouteRefusal
from core.route_cb import resolve_provider
from core.route_cb_guard import acquire_cb_guard, get_route_cb
from core.runtime_env import flag_enabled

RETRY_POLICY_FACADE_FLAG: Final[str] = "retry_policy_facade_enabled"
RETRYABLE_STATUSES_ENV: Final[str] = "BRIDGE_RETRY_RETRYABLE_STATUSES"
DEFAULT_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({429, 502, 503, 504})
_ALWAYS_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 425, 429})
_NON_RETRYABLE_GATEWAY_STATUSES: Final[frozenset[int]] = frozenset({501, 505})


def _safe_status(code: int) -> bool:
    """Retry only transient overload/timeout statuses; permanent 4xx are refused."""
    return (
        code in _ALWAYS_RETRYABLE_STATUSES
        or (500 <= code <= 599 and code not in _NON_RETRYABLE_GATEWAY_STATUSES)
    )


def _parse_statuses(raw: str) -> frozenset[int]:
    statuses: set[int] = set()
    for token in raw.replace(";", ",").split(","):
        item = token.strip()
        if not item:
            continue
        try:
            code = int(item)
        except ValueError:
            return DEFAULT_RETRYABLE_STATUSES
        if not _safe_status(code):
            return DEFAULT_RETRYABLE_STATUSES
        statuses.add(code)
    return frozenset(statuses) if statuses else DEFAULT_RETRYABLE_STATUSES


def _statuses_from_env(env: Mapping[str, str]) -> frozenset[int]:
    raw = env.get(RETRYABLE_STATUSES_ENV, "").strip()
    return _parse_statuses(raw) if raw else DEFAULT_RETRYABLE_STATUSES


def _retry_after_seconds(error: BaseException) -> float | None:
    headers = getattr(error, "response_headers", ())
    if not isinstance(headers, Iterable):
        return None
    for name, value in headers:
        if str(name).lower() != "retry-after":
            continue
        try:
            seconds = float(str(value).strip())
        except (TypeError, ValueError, OverflowError):
            return None
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    return None


@dataclass(frozen=True)
class RetryPolicySettings:
    """Immutable per-request snapshot of retry policy switches and statuses."""

    facade_enabled: bool
    retryable_statuses: frozenset[int]

    @classmethod
    def from_env(cls) -> RetryPolicySettings:
        return cls(
            facade_enabled=flag_enabled(RETRY_POLICY_FACADE_FLAG),
            retryable_statuses=_statuses_from_env(os.environ),
        )


class RetryPolicyEngine:
    """Classifies retryable outcomes and computes bounded retry delays."""

    def __init__(self, settings: RetryPolicySettings | None = None) -> None:
        self.settings = settings or RetryPolicySettings.from_env()

    @property
    def facade_enabled(self) -> bool:
        return self.settings.facade_enabled

    def is_retryable_status(self, status_code: int) -> bool:
        return self.facade_enabled and status_code in self.settings.retryable_statuses

    def kind_for_status(self, status_code: int) -> str:
        """Return the orchestrator failure kind for a configured transient status."""
        if not self.is_retryable_status(status_code):
            return "forbidden"
        return "transport" if status_code == 502 else "transient"

    def delay_for_error(
        self,
        policy: RetryPolicy,
        attempt: int,
        remaining_s: float,
        error: BaseException | None,
    ) -> float | None:
        """Jittered backoff, optionally waiting for Retry-After within existing cap."""
        delay = policy.compute_delay(attempt, remaining_s)
        if delay is None or not self.facade_enabled or error is None:
            return delay
        retry_after = _retry_after_seconds(error)
        if retry_after is None:
            return delay
        bounded = min(retry_after, policy.max_delay_s)
        delay = max(delay, bounded)
        return delay if delay < remaining_s else None


def current_retry_policy() -> RetryPolicyEngine:
    return RetryPolicyEngine()


def record_final_failure(
    route: Any, spec: Any, error: BaseException, ports: Any, route_count: int,
) -> RouteRefusal | None:
    """Record route CB/quota state only after retry rotation is exhausted."""
    action = classify_attempt_error(error)
    if action is AttemptErrorAction.LOCAL_NEUTRAL:
        # Локальный neutral-отказ не должен затрагивать route CB.
        return None
    now = time.monotonic()
    candidate = RouteCandidate(
        spec.backend,
        route.model_id,
        spec.backend,
        ports._credential_scope(route, spec),
        f"{route.model_id}:{ports._effort(route)}",
    )
    guard = acquire_cb_guard(
        get_route_cb(ports._RUNTIME),
        candidate,
        (resolve_provider(route, spec), route.model_id, spec.backend),
        now,
        route_count,
    )
    if guard.blocked:
        guard.release()
        return None
    try:
        if action is AttemptErrorAction.UPSTREAM_REFUSAL and isinstance(error, RouteRefusal):
            return guard.record_error(
                error,
                route.host,
                ports._route_failover(route, spec.backend),
                QuotaRules.from_config(),
            )
        guard.record_exception(error)
        return None
    finally:
        guard.release()


def make_record_final_failure(
    route: Any,
    by_backend: Mapping[str, Any],
    ports: Any,
    route_count: int,
) -> Any:
    def record(backend: str, error: BaseException) -> RouteRefusal | None:
        spec = by_backend.get(backend)
        if spec is not None:
            return record_final_failure(route, spec, error, ports, route_count)
        return None

    return record
