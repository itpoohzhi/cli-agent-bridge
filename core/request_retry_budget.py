"""Shared process budget admission with optional bounded cold-start borrowing."""
from __future__ import annotations

import os
from typing import Any, Protocol

from core.retry_control import MAX_RETRY_RATIO, MAX_TOTAL_ATTEMPTS_LIMIT, RetryReservation, RetryTokenBucket, validate_retry_sizing
from core.route_health_policy import RetryBudgetConfig
from core.runtime_env import NumSpec, parse_number

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from fnmatch import fnmatchcase
from functools import wraps
from dataclasses import dataclass, replace
import json
import uuid

from core.malformed_tool_policy import RetryContext, extract_retry_context
from core.operation_ledger import AttemptDecision, OperationState, get_process_ledger, durable_retry_ledger_enabled
from core.route_attempts import RouteRefusal
from core.sse_terminal_contract import TerminalReasonCode




def _no_operation_id_route_allowed(route_id: str) -> bool:
    raw = os.environ.get('BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES', '')
    return bool(route_id) and any(fnmatchcase(route_id, part.strip()) for part in raw.split(',') if part.strip())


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


@dataclass
class _LedgerBinding:
    context: RetryContext
    route: str
    reservation: LedgerRetryReservation | None = None
    model_id: str = ''


_LEDGER_REQUEST: ContextVar[_LedgerBinding | None] = ContextVar('durable_retry_request', default=None)


def _ledger_refusal(reason: str) -> RouteRefusal:
    return RouteRefusal(409, (('Content-Type', 'application/json'),),
                        json.dumps({'error': {'code': reason, 'message': reason}}).encode())


class LedgerRetryReservation(RetryReservation):
    """The persistent counter is authoritative; consume never refunds an attempt."""

    def __init__(self, binding: _LedgerBinding) -> None:
        super().__init__(RetryTokenBucket(None), 0, 0)
        self.ledger = get_process_ledger()
        self.context, self.route = binding.context, binding.route
        self.route_id = binding.model_id
        self.operation_id = self.context.operation_id or uuid.uuid4().hex
        cap = self.ledger.attempt_cap(self.context.operation_id, self.context.options) if self.ledger.available else 0
        if not self.context.operation_id and self.context.options.trusted_caller and not _no_operation_id_route_allowed(self.route_id):
            cap = 1
        self._initial_cap = cap
        self.decision = AttemptDecision(True, 0, cap, OperationState.NEW, '')
        self._released = False
        self.active = False
        self.published = False
        self._published = False
        self._max_total = max(1, cap)

    def _begin(self) -> AttemptDecision:
        options = self.context.options
        if not self.context.operation_id:
            options = replace(options, requested_budget=self._initial_cap)
        return self.ledger.begin_attempt(self.operation_id, self.route, self.context.body_sha256, options)

    @property
    def max_total_attempts(self) -> int:
        return self._max_total

    @property
    def reserved(self) -> int:
        return self.max_total_attempts - 1

    def consume(self) -> bool:
        return (not self._released and not self.published and self.decision.allowed
                and self.decision.attempt < self.decision.max_attempts and self.ledger.available)

    def release_unused(self) -> int:
        self._released = True
        return 0

    def before_publish(self) -> None:
        if self.published:
            return
        if not self.ledger.mark_publish_intent(self.operation_id, self.route):
            raise _ledger_refusal(TerminalReasonCode.RETRY_LEDGER_UNAVAILABLE)
        self.published = True

    def after_publish(self) -> None:
        if self._published:
            return
        if not self.ledger.mark_published(self.operation_id, self.route):
            raise _ledger_refusal(TerminalReasonCode.RETRY_LEDGER_UNAVAILABLE)
        self._published = True

    @contextmanager
    def execution(
        self,
        *,
        is_failover_eligible: Callable[[BaseException], bool] | None = None,
    ) -> Iterator[None]:
        if self.active:
            yield
            return
        if self._released:
            raise _ledger_refusal(TerminalReasonCode.RETRY_BUDGET_EXHAUSTED)
        first = self.decision.attempt == 0
        self.decision = self._begin()
        if first:
            self._max_total = max(1, self.decision.max_attempts - self.decision.attempt + 1)
        if not self.decision.allowed:
            raise _ledger_refusal(self.decision.reason_code or TerminalReasonCode.RETRY_BUDGET_EXHAUSTED)
        self.active = True
        try:
            yield
        except BaseException as error:
            checker = (
                is_failover_eligible
                if is_failover_eligible is not None
                else _FAILOVER_CHECK.get()
            )
            allow_failover = bool(checker is not None and checker(error))
            _ = self.ledger.mark_uncommitted_failure(
                self.operation_id,
                self.route,
                permanent=_permanent(error, allow_failover=allow_failover),
            )
            raise
        else:
            # Even an empty successful transport cannot be replayed automatically.
            if not self.published:
                self.before_publish()
                self.after_publish()
        finally:
            self.active = False


_FAILOVER_CHECK: ContextVar[Callable[[BaseException], bool] | None] = ContextVar(
    "ledger_failover_check",
    default=None,
)


@contextmanager
def ledger_failover_check(
    predicate: Callable[[BaseException], bool] | None,
) -> Iterator[None]:
    token = _FAILOVER_CHECK.set(predicate)
    try:
        yield
    finally:
        _FAILOVER_CHECK.reset(token)


def _permanent(error: BaseException, *, allow_failover: bool = False) -> bool:
    if allow_failover:
        return False
    from core.request_retry_orchestrator import failure_kind
    return failure_kind(error) not in ('presend', 'transport', 'transient', 'empty_result', 'circuit_open')


def current_ledger_reservation() -> LedgerRetryReservation | None:
    binding = _LEDGER_REQUEST.get()
    return binding.reservation if binding is not None else None


def begin_ledger_request() -> LedgerRetryReservation:
    binding = _LEDGER_REQUEST.get()
    if binding is None:
        binding = _LedgerBinding(extract_retry_context({}, b''), '')
    if binding.reservation is None:
        binding.reservation = LedgerRetryReservation(binding)
    return binding.reservation


@contextmanager
def ledger_request_scope(route: Any) -> Iterator[None]:
    if _LEDGER_REQUEST.get() is not None or not durable_retry_ledger_enabled():
        yield
        return
    ingress = getattr(route, 'ingress', None)
    raw = getattr(ingress, 'raw', b'')
    trusted = getattr(ingress, 'hub_auth_ok', False) is True
    try:
        context = extract_retry_context(list(route.handler.headers.items()), raw, trusted)
    except ValueError:
        raise _ledger_refusal(TerminalReasonCode.UPSTREAM_PERMANENT) from None
    binding = _LedgerBinding(context, route.handler.path.split('?', 1)[0] + ':' + route.model_id, model_id=route.model_id)
    token = _LEDGER_REQUEST.set(binding)
    emit = getattr(route.handler, '_emit', None)
    if emit is not None:
        route.handler._emit = _ledger_emit(emit)
    try:
        yield
    finally:
        if binding.reservation is not None:
            binding.reservation.release_unused()
        if emit is not None:
            route.handler._emit = emit
        _LEDGER_REQUEST.reset(token)


def ledger_attempt_scope(
    *,
    is_failover_eligible: Callable[[BaseException], bool] | None = None,
) -> AbstractContextManager[None]:
    if _LEDGER_REQUEST.get() is None:
        return nullcontext()
    return begin_ledger_request().execution(is_failover_eligible=is_failover_eligible)


class PublicationReservation(Protocol):
    active: bool

    def before_publish(self) -> None: ...
    def after_publish(self) -> None: ...


class PublicationSink(Protocol):
    def write(self, data: bytes) -> None: ...


class PublicationEmitter(Protocol):
    def __call__(self, data: str) -> object: ...


def _ledger_emit(emit: PublicationEmitter) -> PublicationEmitter:
    def publish(data: str) -> object:
        reservation = current_ledger_reservation()
        if reservation is None or not reservation.active or not data:
            return emit(data)
        reservation.before_publish()
        result = emit(data)
        reservation.after_publish()
        return result
    return publish


def ledger_bound_route(function: Callable[..., None]) -> Callable[..., None]:
    @wraps(function)
    def dispatch(route: Any, *args: Any, **kwargs: Any) -> None:
        with ledger_request_scope(route):
            function(route, *args, **kwargs)
    return dispatch
