"""Single owner of all additional upstream attempts for an original request."""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.request_retry_scope import RequestRetryScope
from core.resilience import RetryPolicy
from core.retry_control import RetryReservation
from core.route_attempts import BRIDGE_OWNER, STATELESS_REPLAY_ENDPOINTS, RouteRefusal, evaluate_replay, parse_upstream_error
from core.route_health_policy import RetryBudgetConfig, compute_attempt_decision
from core.routing_contract import PreSendTransientError
from core.runtime_env import flag_enabled
from core.turn_resilience_facade import hub_content_committed
from core.stream_resilience_runtime import StreamResilienceConfig


class RetryFailure(RouteRefusal):
    """Explicit transport/empty outcome; retains causal exception via raise-from."""

    def __init__(self, kind: str, status: int = 502) -> None:
        super().__init__(status, (("Content-Type", "application/json"),), json.dumps({"error": {"code": kind, "message": kind}}).encode())
        self.kind = kind
        self.error_code = kind


def failure_kind(error: BaseException) -> str:
    if isinstance(error, RetryFailure):
        return error.kind
    if isinstance(error, (PreSendTransientError, AdapterPreSendError)) and not isinstance(error, RouteRefusal):
        return "presend"
    if not isinstance(error, RouteRefusal):
        return "internal"
    code = getattr(error, "error_code", "") or parse_upstream_error(error.response_body or b"")[0]
    if code == "all_routes_open":
        return "circuit_open"
    if error.status_code == 502:
        if code == "empty_result":
            return "empty_result"
        return "transport" if code in {"upstream_http_502", "upstream_unavailable", "upstream_stream_error", "passthrough_stream_incomplete", "resident_stream_incomplete", "resident_protocol_failed", "turn_timeout"} else "internal"
    if code == "empty_result":
        return "empty_result"
    return "transient" if error.status_code in (503, 504) else "forbidden"


class RequestRetryOrchestrator:
    """Budget includes same-route, failover, keepalive and empty retries alike."""

    def __init__(self, scope: RequestRetryScope, config: RetryBudgetConfig,
                 reservation: RetryReservation, policy: RetryPolicy,
                 cancelled: Callable[[], bool], *, tools_safe: bool = True,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 key_failover: Callable[[str, str, BaseException], bool] = lambda a, b, e: False) -> None:
        self.scope, self.config, self.reservation, self.policy = scope, config, reservation, policy
        self.cancelled, self.clock, self.sleep = cancelled, clock, sleep
        self.tools_safe, self.key_failover = tools_safe, key_failover
        self.attempts = self.empty_retries = 0
        self.deadline = clock() + config.total_budget_s - config.reserve_s
        self.attempt_timeout_s = compute_attempt_decision(config, 0, 0).attempt_budget_s
        self.poll_interval_s = StreamResilienceConfig.from_env().early_poll_interval_s

    def _allowed(self, error: BaseException) -> bool:
        scope, kind = self.scope, failure_kind(error)
        if self.cancelled() or hub_content_committed(scope.tracker, scope.content_committed) or scope.possible_effect_reached:
            return False
        if scope.headers_committed and not scope.flags.retry_after_keepalive_headers_enabled:
            return False
        if kind == "empty_result" and (not scope.flags.empty_result_detection_enabled or self.empty_retries):
            return False
        if kind == "maybe_sent" and not (scope.flags.maybe_sent_retry_enabled and flag_enabled("maybe_sent_retry_enabled")):
            return False
        if kind not in ("presend", "transport", "transient", "empty_result", "maybe_sent", "circuit_open"):
            return False
        if kind in ("empty_result", "maybe_sent") and (scope.endpoint not in STATELESS_REPLAY_ENDPOINTS or not self.tools_safe or scope.execution_mode == "server"):
            return False
        presend = kind in ("presend", "circuit_open")
        facts = {"status_code": 502, "wire_send_started": not presend, "endpoint": scope.endpoint,
                 "tool_side_effects": not self.tools_safe, "downstream_committed": scope.content_committed,
                 "retry_owner": BRIDGE_OWNER, "max_total_attempts": self.reservation.max_total_attempts,
                 "canonical_model_id": scope.model, "effort": scope.effort, "allow_empty_effort": scope.flags.retry_replay_gate_fix_enabled}
        return evaluate_replay(facts)["replay_allowed"] is True

    def _pause(self) -> bool:
        remaining = self.scope.retry_deadline(self.deadline) - self.clock()
        delay = self.policy.compute_delay(self.attempts - 1, remaining)
        if delay is None or remaining <= delay + self.attempt_timeout_s:
            return False
        end = self.clock() + delay
        while self.clock() < end:
            if self.cancelled():
                return False
            self.sleep(min(end - self.clock(), self.poll_interval_s))
        return not self.cancelled() and self.scope.retry_deadline(self.deadline) - self.clock() > self.attempt_timeout_s

    def run(self, routes: Sequence[str], execute: Callable[[str], None]) -> None:
        backend, remaining = routes[0], list(routes[1:])
        while not self.cancelled():
            self.attempts += 1
            try:
                execute(backend)
                return
            except (RouteRefusal, PreSendTransientError, AdapterPreSendError) as error:
                target = self._target(backend, remaining, error)
                if target is None or self.attempts >= self.reservation.max_total_attempts:
                    raise
                if not self._pause():
                    raise
                if failure_kind(error) == "maybe_sent" and not flag_enabled("maybe_sent_retry_enabled"):
                    raise
                if not self.reservation.consume():
                    raise
                self.empty_retries += int(failure_kind(error) == "empty_result")
                backend = target

    def _target(self, backend: str, remaining: list[str], error: BaseException) -> str | None:
        flags = self.scope.flags
        if not self._allowed(error):
            if not (flags.request_retry_failover_enabled and remaining and not self.scope.content_committed
                    and not self.cancelled() and not self.scope.possible_effect_reached and self.tools_safe
                    and self.scope.endpoint in STATELESS_REPLAY_ENDPOINTS
                    and (not self.scope.headers_committed or flags.retry_after_keepalive_headers_enabled)
                    and self.key_failover(backend, remaining[0], error)):
                return None
        if flags.request_retry_failover_enabled and remaining:
            return remaining.pop(0)
        return backend if flags.request_retry_same_route_enabled and failure_kind(error) != "circuit_open" and self._allowed(error) else None
