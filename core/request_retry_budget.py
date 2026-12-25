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
from core.operation_ledger import AttemptDecision, DurableOperationLedger, OperationState, get_process_ledger, durable_retry_ledger_enabled
from core.route_attempts import RouteRefusal, is_credential_refusal, is_policy_refusal
from core.sse_terminal_contract import TerminalReasonCode


_NO_OPERATION_ID_CAP = 2  # primary + one failover after a pre-output credential refusal


def _no_operation_id_cap(ledger: DurableOperationLedger, requested: int | None) -> int:
    """Cap without an operation id: never above the hard cap or the caller's budget.

    `requested_budget=0` means zero retries, i.e. exactly one total attempt, exactly
    as `DurableOperationLedger.attempt_cap` reads the same field.
    """
    hard = ledger.config.hard_attempt_cap if ledger.config is not None else _NO_OPERATION_ID_CAP
    budget = _NO_OPERATION_ID_CAP if requested is None else max(1, requested)
    return min(_NO_OPERATION_ID_CAP, hard, budget)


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
        self._auth_failover_only = (not self.context.operation_id and self.context.options.trusted_caller
                                    and not _no_operation_id_route_allowed(self.route_id))
        if self.ledger.available and self._auth_failover_only:
            cap = _no_operation_id_cap(self.ledger, self.context.options.requested_budget)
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
            self._record_failure(error, is_failover_eligible)
            raise
        else:
            # Even an empty successful transport cannot be replayed automatically.
            if not self.published:
                self.before_publish()
                self.after_publish()
        finally:
            self.active = False

    def _refusal_flags(self, error: BaseException) -> tuple[bool, bool, bool]:
        pre_publish = not self.published and not self._published
        policy_refusal = isinstance(error, RouteRefusal) and is_policy_refusal(error.status_code, error.response_body or b'')
        auth = (pre_publish and not policy_refusal and isinstance(error, RouteRefusal)
                and is_credential_refusal(error.status_code, error.response_body or b''))
        return pre_publish, policy_refusal, auth

    def _allow_failover(self, checker_ok: bool, pre_publish: bool, policy: bool, auth: bool) -> bool:
        return (pre_publish and not policy and checker_ok
                and (not self._auth_failover_only or auth))

    def _record_failure(
        self, error: BaseException, is_failover_eligible: Callable[[BaseException], bool] | None = None,
    ) -> None:
        pre_publish, policy_refusal, auth = self._refusal_flags(error)
        checker = is_failover_eligible if is_failover_eligible is not None else _FAILOVER_CHECK.get()
        eligible = auth if checker is None else self._allow_failover(bool(checker(error)), pre_publish, policy_refusal, auth)
        cap_hit = (not self.context.operation_id and eligible
                   and self.decision.attempt >= _NO_OPERATION_ID_CAP)
        permanent = policy_refusal or cap_hit or _permanent(error, allow_failover=eligible)
        _ = self.ledger.mark_uncommitted_failure(self.operation_id, self.route, permanent=permanent)
        if permanent or (self._auth_failover_only and not auth):
            self._released = True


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
