"""Single owner of all additional upstream attempts for an original request."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from typing import Any

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.error_taxonomy import BridgeErrorCode, map_bridge_failure_code
from core.refusal_error_view import extract_refusal_error_view
from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_scope import RequestRetryScope
from core.resilience import RetryPolicy
from core.retry_control import RetryReservation
from core.retry_policy_engine import RetryPolicyEngine
from core.route_attempts import (
    BRIDGE_OWNER,
    STATELESS_REPLAY_ENDPOINTS,
    RouteRefusal,
    evaluate_replay,
    parse_upstream_error,
)
from core.route_health_policy import RetryBudgetConfig, compute_attempt_decision
from core.routing_contract import PreSendTransientError
from core.runtime_env import flag_enabled
from core.turn_resilience_facade import hub_content_committed
from core.stream_resilience_runtime import StreamResilienceConfig

_NON_RETRYABLE_BRIDGE_CODES: frozenset[BridgeErrorCode] = frozenset(
    {
        BridgeErrorCode.INVALID_REQUEST,
        BridgeErrorCode.CONTEXT_LENGTH_EXCEEDED,
        BridgeErrorCode.PROMPT_TOO_LARGE,
        BridgeErrorCode.AUTHENTICATION_FAILED,
        BridgeErrorCode.PERMISSION_DENIED,
        BridgeErrorCode.MODEL_NOT_FOUND,
        BridgeErrorCode.CONTRACT_VIOLATION,
    }
)

_NON_RETRYABLE_STREAM_TOKENS: frozenset[str] = frozenset(
    {
        "content_filter",
        "invalid_request",
        "invalid_request_error",
        "context_length_exceeded",
        "prompt_too_large",
        "authentication_error",
        "authentication_failed",
        "invalid_api_key",
        "permission_error",
        "permission_denied",
        "model_not_found",
        "contract_violation",
    }
)

_LEGACY_TRANSPORT_502_CODES: frozenset[str] = frozenset(
    {
        "upstream_http_502",
        "upstream_unavailable",
        "upstream_stream_error",
        "passthrough_stream_incomplete",
        "resident_stream_incomplete",
        "resident_protocol_failed",
        "turn_timeout",
    }
)


class RetryFailure(RouteRefusal):
    """Explicit transport/empty outcome; retains causal exception via raise-from."""

    def __init__(self, kind: str, status: int = 502) -> None:
        super().__init__(
            status,
            (("Content-Type", "application/json"),),
            json.dumps({"error": {"code": kind, "message": kind}}).encode(),
        )
        self.kind = kind
        self.error_code = kind


def _is_non_retryable_stream_client_error(code: str, err_type: str) -> bool:
    """Проверяет, относится ли stream-отказ к неретраимой клиентской ошибке."""
    for raw_token in (code, err_type):
        token = raw_token.strip()
        if not token:
            continue
        lowered = token.lower()
        if lowered in _NON_RETRYABLE_STREAM_TOKENS:
            return True
        if map_bridge_failure_code(token) in _NON_RETRYABLE_BRIDGE_CODES:
            return True
        if (
            lowered != token
            and map_bridge_failure_code(lowered) in _NON_RETRYABLE_BRIDGE_CODES
        ):
            return True
    return False


def _refusal_code_type(error: RouteRefusal) -> tuple[str, str]:
    view = extract_refusal_error_view(error)
    raw_code = (
        getattr(error, "error_code", "")
        or view.error_code
        or parse_upstream_error(error.response_body or b"")[0]
    )
    raw_type = getattr(error, "error_type", "") or view.error_type
    code = raw_code if isinstance(raw_code, str) else str(raw_code or "")
    err_type = raw_type if isinstance(raw_type, str) else str(raw_type or "")
    return code, err_type


def _special_failure_kind(error: RouteRefusal, code: str, err_type: str) -> str | None:
    if code == "all_routes_open":
        return "circuit_open"
    if code == "empty_result":
        return "empty_result"
    if (
        isinstance(error, UpstreamStreamRefusal)
        or getattr(error, "upstream_stream_error", False) is True
    ):
        return (
            "forbidden"
            if _is_non_retryable_stream_client_error(code, err_type)
            else "transport"
        )
    return None


def _status_failure_kind(status: object, code: str, engine: RetryPolicyEngine) -> str:
    if isinstance(status, int) and engine.facade_enabled:
        return engine.kind_for_status(status)
    if status == 502:
        return "transport" if code in _LEGACY_TRANSPORT_502_CODES else "internal"
    return "transient" if status in (503, 504) else "forbidden"


def failure_kind(
    error: BaseException, policy_engine: RetryPolicyEngine | None = None
) -> str:
    """Классифицирует отказ попытки для политики повторов и failover."""
    if isinstance(error, RetryFailure):
        return error.kind
    if not isinstance(error, RouteRefusal):
        return (
            "presend"
            if isinstance(error, (PreSendTransientError, AdapterPreSendError))
            else "internal"
        )
    code, err_type = _refusal_code_type(error)
    special = _special_failure_kind(error, code, err_type)
    if special is not None:
        return special
    if error.status_code == 502 and getattr(error, "precommit_proven", False) is True:
        # Доказанный pre-commit (loopback, 0 доставленных байт) -> безопасный presend,
        # независимо от строкового `error.code` (`_LEGACY_TRANSPORT_502_CODES`).
        return "presend"
    return _status_failure_kind(
        error.status_code, code, policy_engine or RetryPolicyEngine()
    )


class RequestRetryOrchestrator:
    """Budget includes same-route, failover, keepalive and empty retries alike."""

    record_final_failure: Callable[[str, BaseException], None] | None = None
    deferred_error: BaseException | None = None
    _last_error: BaseException | None = None
    _policy_engine: RetryPolicyEngine | None = None
    fallback_count: int = 0

    def __init__(
        self,
        scope: RequestRetryScope,
        config: RetryBudgetConfig,
        reservation: RetryReservation,
        policy: RetryPolicy,
        cancelled: Callable[[], bool],
        *,
        tools_safe: bool = True,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        key_failover: Callable[[str, str, BaseException], bool] = lambda a, b, e: False,
    ) -> None:
        self.scope, self.config, self.reservation, self.policy = (
            scope,
            config,
            reservation,
            policy,
        )
        self.cancelled, self.clock, self.sleep = cancelled, clock, sleep
        self.tools_safe, self.key_failover = tools_safe, key_failover
        self.attempts = self.empty_retries = 0
        self.deadline = clock() + config.total_budget_s - config.reserve_s
        self.attempt_timeout_s = compute_attempt_decision(config, 0, 0).attempt_budget_s
        self.poll_interval_s = StreamResilienceConfig.from_env().early_poll_interval_s

    @property
    def policy_engine(self) -> RetryPolicyEngine:
        if self._policy_engine is None:
            self._policy_engine = RetryPolicyEngine()
        return self._policy_engine

    def note_telemetry(self, route: Any) -> None:
        meta = getattr(route.handler, "_telemetry_meta", None)
        if callable(meta):
            meta(
                retry_count=max(self.attempts - 1, 0),
                fallback_count=self.fallback_count,
            )

    def should_defer_failure(self, error: BaseException) -> bool:
        """Defer CB/quota recording while a retryable attempt may still rotate."""
        if not self.policy_engine.facade_enabled:
            return False
        kind = failure_kind(error, self.policy_engine)
        return kind in ("presend", "transport", "transient") and self._allowed(error)

    def _record_deferred(self, backend: str, error: BaseException) -> None:
        if self.deferred_error is error:
            self.deferred_error = None
            if self.record_final_failure is not None:
                self.record_final_failure(backend, error)

    def _allowed(self, error: BaseException) -> bool:
        scope, kind = self.scope, failure_kind(error)
        if (
            self.cancelled()
            or hub_content_committed(scope.tracker, scope.content_committed)
            or scope.possible_effect_reached
        ):
            return False
        if (
            scope.headers_committed
            and not scope.flags.retry_after_keepalive_headers_enabled
        ):
            return False
        if kind == "empty_result" and (
            not scope.flags.empty_result_detection_enabled or self.empty_retries
        ):
            return False
        if kind == "maybe_sent" and not (
            scope.flags.maybe_sent_retry_enabled
            and flag_enabled("maybe_sent_retry_enabled")
        ):
            return False
        if kind not in (
            "presend",
            "transport",
            "transient",
            "empty_result",
            "maybe_sent",
            "circuit_open",
        ):
            return False
        if kind in ("empty_result", "maybe_sent") and (
            scope.endpoint not in STATELESS_REPLAY_ENDPOINTS
            or not self.tools_safe
            or scope.execution_mode == "server"
        ):
            return False
        presend = kind in ("presend", "circuit_open")
        facts = {
            "status_code": 502,
            "wire_send_started": not presend,
            "endpoint": scope.endpoint,
            "tool_side_effects": not self.tools_safe,
            "downstream_committed": scope.content_committed,
            "retry_owner": BRIDGE_OWNER,
            "max_total_attempts": self.reservation.max_total_attempts,
            "canonical_model_id": scope.model,
            "effort": scope.effort,
            "allow_empty_effort": scope.flags.retry_replay_gate_fix_enabled,
        }
        return evaluate_replay(facts)["replay_allowed"] is True

    def _pause(self) -> bool:
        remaining = self.scope.retry_deadline(self.deadline) - self.clock()
        delay = self.policy_engine.delay_for_error(
            self.policy, self.attempts - 1, remaining, self._last_error
        )
        if delay is None or remaining <= delay + self.attempt_timeout_s:
            return False
        end = self.clock() + delay
        while self.clock() < end:
            if self.cancelled():
                return False
            self.sleep(min(end - self.clock(), self.poll_interval_s))
        return (
            not self.cancelled()
            and self.scope.retry_deadline(self.deadline) - self.clock()
            > self.attempt_timeout_s
        )

    def _retry_target(
        self, backend: str, remaining: list[str], error: BaseException
    ) -> str | None:
        target = self._target(backend, remaining, error)
        if target is None or self.attempts >= self.reservation.max_total_attempts:
            return None
        if target != backend:
            self._record_deferred(backend, error)
            self.fallback_count += 1
        if not self._pause():
            return None
        if failure_kind(error, self.policy_engine) == "maybe_sent" and not flag_enabled(
            "maybe_sent_retry_enabled"
        ):
            return None
        if not self.reservation.consume():
            return None
        self.empty_retries += int(
            failure_kind(error, self.policy_engine) == "empty_result"
        )
        return target

    def run(self, routes: Sequence[str], execute: Callable[[str], None]) -> None:
        backend, remaining = routes[0], list(routes[1:])
        while not self.cancelled():
            self.attempts += 1
            try:
                execute(backend)
                self.deferred_error = None
                return
            except (RouteRefusal, PreSendTransientError, AdapterPreSendError) as error:
                self._last_error = error
                target = self._retry_target(backend, remaining, error)
                if target is None:
                    self._record_deferred(backend, error)
                    raise
                backend = target
                if self.cancelled():
                    self._record_deferred(backend, error)
                    return
            except BaseException:
                if self.deferred_error is not None:
                    self._record_deferred(backend, self.deferred_error)
                raise

    def _target(
        self, backend: str, remaining: list[str], error: BaseException
    ) -> str | None:
        flags = self.scope.flags
        if not self._allowed(error):
            if not (
                flags.request_retry_failover_enabled
                and remaining
                and not self.scope.content_committed
                and not self.cancelled()
                and not self.scope.possible_effect_reached
                and self.tools_safe
                and self.scope.endpoint in STATELESS_REPLAY_ENDPOINTS
                and (
                    not self.scope.headers_committed
                    or flags.retry_after_keepalive_headers_enabled
                )
                and self.key_failover(backend, remaining[0], error)
            ):
                return None
        if flags.request_retry_failover_enabled and remaining:
            return remaining.pop(0)
        return (
            backend
            if flags.request_retry_same_route_enabled
            and failure_kind(error) != "circuit_open"
            and self._allowed(error)
            else None
        )
