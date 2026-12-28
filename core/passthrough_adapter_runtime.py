"""Одна физическая попытка passthrough с единственным владельцем cleanup."""

# pyright: reportAny=false, reportExplicitAny=false
from __future__ import annotations

import http.client
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Protocol, TypedDict, cast, final

from core import defaults as D, passthrough_precommit, waf_403_classifier
from core.request_retry_transport import bind_scoped_deadline, raise_scoped_open_error, raise_scoped_refusal
from core.backend_adapter import PreSendTransientError
from core.liveness_signals import LivenessWindow, backend_via_stream_disabled, passthrough_window
from core.nonstream_aggregator import internal_stream_body, request_deadlines
from core.nonstream_resilience import nonstream_retry_headers_eligible
from core.nonstream_usage import internal_usage_injected
from core.passthrough_abort_fsm import PassthroughAbortFSM, abort_socket_locked, fsm_enabled, pick_reopen_fn
from core.passthrough_client_gone import check_open_client_gone, latch_client_gone
from core.passthrough_sliding_window import FLAG_PASSTHROUGH_SLIDING_WINDOW, open_sliding_deadline
from core.passthrough_stream_options import (BoundedNegativeCache, model_scope_hash, prepare_stream_usage_body, should_retry_stream_options, strip_stream_options)
from core.refusal_policy import emit_local_refusal, is_canonical_local_refusal, transport_refusal
from core.route_attempts import RouteRefusal, evaluate_presend_candidate, failover_from_mapping
from core.runtime_env import flag_enabled
from core.responses_request_codec import ResponsesRequestError
from core.slot_acquire import acquire_slot_cancellable
from core.transport_credentials import credential_ready
from core.v2_attempt import AttemptFsm, DeliveryState, SlotTracker

class ResponseSink(Protocol):
    """Структурный порт ответа, не зависящий от реализации адаптера."""

    def client_gone(self) -> bool: ...
class _OptionalRequestOptions(TypedDict, total=False):
    window: LivenessWindow | None

class HandleRequestOptions(_OptionalRequestOptions):
    """Прежние keyword-аргументы handle; неизвестные ключи отклоняет DTO."""
    path: str
    raw_body: bytes
    request: Mapping[str, Any]
    headers: Mapping[str, str]
    sink: ResponseSink

@dataclass(frozen=True, slots=True, kw_only=True)
class PassthroughRequest:
    """Вход одной попытки, без копирования тела или изменения caller request."""
    path: str
    raw_body: bytes
    request: Mapping[str, Any]
    headers: Mapping[str, str]
    sink: ResponseSink
    window: LivenessWindow | None = None

@dataclass(frozen=True, slots=True)
class RuntimeOptions:
    """Порты прежних настроек, включая живую функцию флага фасада."""
    queue_timeout_s: float = 900.0
    sliding_enabled: Callable[[], bool] = partial(flag_enabled, FLAG_PASSTHROUGH_SLIDING_WINDOW)
    deadlines_fn: Callable[..., tuple[float, float]] = request_deadlines


class PassthroughRouteRefusal(RouteRefusal):
    """HTTP-отказ до commit; намеренно не является транспортной ошибкой.

    Ранее класс наследовал ``PreSendTransientError`` ради старого catch, из-за
    чего классификация исхода записывала отказ 503/429 как FAIL_TRANSPORT.
    Все места перехвата уже ловят ``RouteRefusal`` вместе с транспортом.
    """

    def __init__(self, status: int, headers: tuple[tuple[str, str], ...], body: bytes) -> None:
        RouteRefusal.__init__(self, status, headers, body)


_FAIL_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:@/-]{1,128}")


def _fail_token(value: Any) -> str:
    """Только короткий идентификатор без разделителей строк допускается в fail-лог."""
    return value if isinstance(value, str) and _FAIL_TOKEN_RE.fullmatch(value) else "-"


def fail_context(request: Mapping[str, Any] | None, headers: Mapping[str, str] | None, host: Any = None) -> tuple[str, str]:
    """Безопасные (model, request_id) для `passthrough fail`: заголовок, extra_body, тело."""
    header_name = getattr(host, "REQUEST_ID_HEADER", None)
    if not isinstance(header_name, str) or not header_name:
        header_name = "X-Request-Id"
    request_map = request if isinstance(request, Mapping) else {}
    lowered = {str(key).lower(): value for key, value in headers.items()} if isinstance(headers, Mapping) else {}
    request_id: Any = lowered.get(header_name.lower())
    extra = request_map.get("extra_body")
    if request_id is None and isinstance(extra, Mapping):
        request_id = extra.get("request_id")
    if request_id is None:
        request_id = request_map.get("request_id")
    return _fail_token(request_map.get("model")), _fail_token(request_id)


def _pooling_enabled() -> bool:
    value = os.environ.get("BRIDGE_CONNECTION_POOLING_ENABLED", "1")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _response_reusable(response: http.client.HTTPResponse) -> bool:
    """Проверяет завершённость ответа и ограничения keepalive на уровне HTTP."""
    if not response.isclosed() or response.will_close:
        return False
    content_type = (response.getheader("Content-Type") or "").lower()
    unbounded = response.getheader("Content-Length") is None
    if "text/event-stream" in content_type and unbounded:
        return False
    tokens = (response.getheader("Connection") or "").lower().split(",")
    return "close" not in {token.strip() for token in tokens}


@final
class _RequestRuntime:
    def __init__(self, adapter: Any, exchange: PassthroughRequest, options: RuntimeOptions) -> None:
        self.adapter, self.delivery, self.slot_tracker = adapter, DeliveryState.NOT_SENT, SlotTracker()
        raw = adapter._with_body_defaults(exchange.raw_body)
        supports_fn = getattr(adapter, "_supports_stream_options", None)
        supports = bool(supports_fn(exchange.path, exchange.request)) if callable(supports_fn) else True
        cache = getattr(adapter, "_stream_opt_neg_cache", None)
        if cache is None:
            cache = BoundedNegativeCache(ttl_s=D.BRIDGE_PASSTHROUGH_STREAM_OPTIONS_NEG_TTL_S, max_entries=D.BRIDGE_PASSTHROUGH_STREAM_OPTIONS_NEG_CACHE_MAX)
            setattr(adapter, "_stream_opt_neg_cache", cache)
        self._stream_opt_cache = cache
        self._stream_opt_key = (str(getattr(adapter, "id", "")), str(getattr(adapter, "_port", "")), model_scope_hash(exchange.request.get("model")), str(exchange.path))
        internal = internal_stream_body(exchange.path, exchange.request, raw, supports_stream_options=supports and not cache.is_rejected(self._stream_opt_key, time.monotonic()), backend_config=getattr(adapter, "config", None))
        self.internal = internal is not None
        backend_cfg = getattr(adapter, "config", None)
        window = exchange.window
        if exchange.window is not None and backend_via_stream_disabled(backend_cfg):
            window = passthrough_window(adapter.limits, exchange.path, exchange.request, backend_cfg)
        if internal is not None:
            window = window or passthrough_window(adapter.limits, exchange.path, exchange.request, backend_cfg)
            raw, self._stream_options_injected = internal, internal_usage_injected(raw, internal)
        else:
            enabled = flag_enabled("BRIDGE_PASSTHROUGH_STREAM_USAGE_ENABLED") if os.getenv("BRIDGE_PASSTHROUGH_STREAM_USAGE_ENABLED") is not None else D.BRIDGE_PASSTHROUGH_STREAM_USAGE_ENABLED
            raw, self._stream_options_injected = prepare_stream_usage_body(exchange.path, exchange.request, raw, enabled=enabled, supports=supports, negative_hit=cache.is_rejected(self._stream_opt_key, time.monotonic()))
        path = exchange.path
        prepare_wire = getattr(adapter, "_prepare_wire_exchange", None)
        uses_responses = getattr(adapter, "_uses_responses_api", None)
        if callable(prepare_wire) and callable(uses_responses) and uses_responses():
            path, raw = cast(tuple[str, bytes], prepare_wire(path, raw, exchange.request, internal_stream=self.internal))
        self.affinity_info: dict[str, str] = {}
        self.computed_upstream_headers = adapter._upstream_headers(raw, exchange.headers, affinity_out=self.affinity_info)
        self.deadline, self.open_deadline = options.deadlines_fn(adapter.limits, self.internal)
        self.slide = open_sliding_deadline(self.deadline, adapter.limits, self.internal, exchange.request, options.sliding_enabled)
        window, self.slide = passthrough_precommit.request_window(window, self.slide)
        self.slide = bind_scoped_deadline(exchange.sink, self.slide)
        self.exchange = replace(exchange, path=path, raw_body=raw, window=window)
        self.connection: http.client.HTTPConnection | None = None
        self.response: http.client.HTTPResponse | None = None
        self.error_content_type: str | None = None
        self.error_body: bytes | None = None
        self.successful, self.pooling = False, False
        self._socket: socket.socket | None = None
        self._stop, self._aborted = threading.Event(), threading.Event()
        self._transport_lock, self._fsm, self.attempt_index = threading.Lock(), PassthroughAbortFSM(self._abort_io), 0
        self.watcher = threading.Thread(target=self._watch, daemon=True, name="passthrough-deadline")

    def _abort_io(self) -> None:
        abort_socket_locked(self._transport_lock, self._stop, self._aborted, self._socket)

    def abort(self) -> None:
        """Прерывает сокет запроса без маскировки причины в FSM."""
        self._fsm.on_explicit_cancel() if fsm_enabled() else self._abort_io()

    def _watch(self) -> None:
        while not self._stop.wait(min(self.adapter.limits.poll_interval_s, max(0.0, self.slide.deadline_s - time.monotonic()))):
            if self.exchange.sink.client_gone():
                if not getattr(getattr(self.exchange.sink, "scope", None), "content_committed", False):
                    latch_client_gone(self.exchange.sink)
                self._fsm.on_client_gone() if fsm_enabled() else self._abort_io()
                return
            if time.monotonic() >= self.slide.deadline_s:
                self._fsm.on_deadline() if fsm_enabled() else self._abort_io()
                return

    def _on_socket(self, sock: socket.socket) -> None:
        with self._transport_lock:
            self._socket = sock
            self._check()
            self.delivery = DeliveryState.MAYBE_SENT
    def _on_pooling(self, enabled: bool) -> None:
        self.pooling = enabled

    def _check(self) -> None:
        if self.exchange.sink.client_gone() or (fsm_enabled() and self._fsm.is_client_cancelled()):
            raise self.adapter._client_gone_exc()
        if (self._fsm.is_timeout() if fsm_enabled() else self._aborted.is_set()) or time.monotonic() >= self.slide.deadline_s:
            raise TimeoutError("upstream deadline exceeded")

    def open_response(self) -> bool:
        request, adapter = self.exchange, self.adapter
        try:
            self._check()
            self.connection, self.response = passthrough_precommit.open_response(
                adapter, cast(passthrough_precommit.PrecommitSink, request.sink), self.slide,
                (request.path, request.raw_body, request.headers, self.computed_upstream_headers),
                (self.open_deadline, self._on_socket, self._on_pooling, self.internal),
            )
            self.delivery = DeliveryState.RESPONSE_STARTED
            self._check()
        except PreSendTransientError as error:
            if check_open_client_gone(request.sink):
                raise adapter._client_gone_exc() from error
            if self.retry_allowed() and getattr(request.sink, "accepts_presend_errors", False):
                raise
            model, request_id = fail_context(request.request, request.headers, adapter.host)
            adapter._fail_io(request.sink, error.status_code == 504 or isinstance(error.__cause__, TimeoutError), model=model, request_id=request_id)
            return False
        except (OSError, EOFError, http.client.HTTPException) as error:
            if fsm_enabled() and (self._fsm.is_client_cancelled() or request.sink.client_gone()):
                self._fsm.on_client_gone()
                latch_client_gone(request.sink)
                raise adapter._client_gone_exc() from error
            if check_open_client_gone(request.sink):
                raise adapter._client_gone_exc() from error
            raise_scoped_open_error(self, error)
            model, request_id = fail_context(request.request, request.headers, adapter.host)
            adapter._fail_io(request.sink, self._is_timeout_error(error), model=model, request_id=request_id)
            return False
        return True
    def retry_allowed(self) -> bool:
        """Повтор требует отсутствия отправки либо явного отказа исполнения."""
        return AttemptFsm.decide_retry(
            self.delivery, attempt_index=self.attempt_index,
            remaining_budget_s=self.open_deadline - time.monotonic(),
        )

    def _is_timeout_error(self, error: BaseException) -> bool:
        deadline_passed, expired = time.monotonic() >= self.slide.deadline_s, (self.exchange.window is not None and self.exchange.window.expired())
        if fsm_enabled():
            return self._fsm.classify_timeout(error, client_gone=self.exchange.sink.client_gone(), deadline_passed=deadline_passed, window_expired=bool(expired))
        return bool(isinstance(error, TimeoutError) or self._aborted.is_set() or deadline_passed or expired)

    def _reopen_response(self) -> http.client.HTTPResponse:
        self.delivery = DeliveryState.REJECTED_BEFORE_EXECUTION
        if self.attempt_index >= 1 or not self.retry_allowed():
            raise RuntimeError("reopen blocked by AttemptFsm")
        self.attempt_index += 1
        request, adapter = self.exchange, self.adapter
        response, self.response = self.response, None
        connection, self.connection = self.connection, None
        try:
            if response is not None:
                response.close()
        finally:
            if connection is not None:
                connection.close()
        self._check()
        self.delivery = DeliveryState.MAYBE_SENT
        self.connection = cast(http.client.HTTPConnection, adapter._open(
            request.path, request.raw_body, request.headers, deadline=self.open_deadline,
            on_socket=self._on_socket, presend_deadline=getattr(request.sink, "presend_deadline", None),
            on_pooling=self._on_pooling, fresh=True, upstream_headers=self.computed_upstream_headers,
        ))
        self.response = cast(passthrough_precommit.PrecommitSink, request.sink).read_response(self.connection, self.slide, adapter.limits.reader_join_timeout_s)
        self.delivery = DeliveryState.RESPONSE_STARTED
        self.slide.relax_socket(self.connection.sock, adapter.limits.read_timeout_s, self.internal)
        self._check()
        return self.response

    def _handle_stream_options_400(self, response: http.client.HTTPResponse) -> tuple[http.client.HTTPResponse, bool]:
        body_400 = self.adapter._read_presend_body(response)
        if should_retry_stream_options(status_code=400, body=body_400, committed_to_client=False, injected_by_hub=True, attempt_index=0):
            self.delivery = DeliveryState.REJECTED_BEFORE_EXECUTION
            if self.retry_allowed():
                self._stream_opt_cache.mark_rejected(self._stream_opt_key, time.monotonic())
                self._stream_options_injected = False
                self.exchange = replace(self.exchange, raw_body=strip_stream_options(self.exchange.raw_body))
                return self._reopen_response(), False
        self.successful = self.adapter._emit_response(response, self.exchange.sink, (body_400, False))
        return response, True
    def respond(self) -> None:
        response, request, adapter = self.response, self.exchange, self.adapter
        if response is None:
            raise RuntimeError("missing_upstream_response")
        scoped = getattr(request.sink, "scope", None) is not None
        if response.status == 400 and self._stream_options_injected and not scoped:
            response, emitted = self._handle_stream_options_400(response)
            if emitted:
                return
            request = self.exchange
        failover = failover_from_mapping(getattr(adapter, "config", None))
        if not 200 <= response.status < 300:
            evaluation = evaluate_presend_candidate(response.status, lambda: adapter._read_presend_body(response), failover)
            if evaluation.body is not None:
                body = evaluation.body
                self.error_body, self.error_content_type = waf_403_classifier.capture_error_body(body), response.getheader("Content-Type")
                headers = tuple(adapter._response_headers(response)) + (("Content-Length", str(len(body))),)
                self._check()
                refusal = transport_refusal(PassthroughRouteRefusal(response.status, headers, body), getattr(adapter, "base_url", None) or (getattr(adapter, "config", None) or {}).get("base_url"))
                raise_scoped_refusal(request.sink, refusal, response.status, body)
                setattr(request.sink, "local_trusted", getattr(refusal, "local_trusted", False))
                if evaluation.is_refusal or is_canonical_local_refusal(refusal):
                    self.delivery = DeliveryState.REJECTED_BEFORE_EXECUTION
                if self.delivery is DeliveryState.REJECTED_BEFORE_EXECUTION and self.retry_allowed() and getattr(request.sink, "accepts_presend_errors", False):
                    raise refusal
                if emit_local_refusal(refusal, request.sink):
                    return
                self.successful = adapter._emit_response(response, request.sink, (body, False))
                return
        self.successful = adapter._respond(
            response, request.request, request.sink, self.deadline,
            on_timeout=(self._fsm.on_deadline if fsm_enabled() else self._abort_io),
            window=request.window, slide=self.slide, headers=request.headers,
            affinity_uuid=self.affinity_info.get("affinity_uuid"),
            affinity_scope=self.affinity_info.get("affinity_scope"),
            reopen=pick_reopen_fn(self.internal, request.sink, self._reopen_response)
            if not scoped and self.attempt_index < 1 and nonstream_retry_headers_eligible(request.headers) else None,
        )

    def trigger_client_gone(self) -> None:
        self._fsm.on_client_gone() if fsm_enabled() else self._abort_io()
        latch_client_gone(self.exchange.sink)

    def _can_reuse(self) -> bool:
        response = self.response
        if not all((_pooling_enabled(), self.pooling, self.successful)) or self._aborted.is_set() or response is None:
            return False
        return _response_reusable(response)

    def close(self) -> None:
        """Останавливает watcher до передачи сокета следующему владельцу."""
        with self._transport_lock:
            self._stop.set()
            self._socket = None
        try:
            if self.watcher.ident is not None:
                self.watcher.join(timeout=self.adapter.limits.reader_join_timeout_s)
        finally:
            connection, response, can_reuse = self.connection, self.response, self._can_reuse()
            self.connection, self.response = None, None
            self._fsm.clear_callback()
            try:
                if response is not None and not can_reuse:
                    response.close()
            finally:
                if connection is not None:
                    self.adapter._pool.release_connection(self.adapter._host, self.adapter._port, connection, can_reuse=can_reuse)


def handle_request(adapter: Any, exchange: PassthroughRequest, options: RuntimeOptions | None = None) -> None:
    from core.passthrough_pool_lease import run_pool_attempt
    run_pool_attempt(adapter, exchange, lambda current, factory: _handle_request(current, exchange, options, factory), _RequestRuntime, fail_context)


def _handle_request(
    adapter: Any, exchange: PassthroughRequest, options: RuntimeOptions | None = None,
    runtime_factory: Any = _RequestRuntime,
) -> None:
    """Исполняет один POST и освобождает слот даже при исключении cleanup."""
    if not credential_ready(adapter.config):
        model, request_id = fail_context(exchange.request, exchange.headers, adapter.host)
        adapter._fail(exchange.sink, 503, "route_unavailable", "upstream credential unavailable", model=model, request_id=request_id)
        return
    settings = options or RuntimeOptions()
    try:
        runtime = runtime_factory(adapter, exchange, settings)
    except ResponsesRequestError as exc:
        model, request_id = fail_context(exchange.request, exchange.headers, adapter.host)
        adapter._fail(exchange.sink, exc.status, "invalid_request_error", str(exc), model=model, request_id=request_id)
        return
    queue_default = float(getattr(adapter.host, "QUEUE_TIMEOUT_S", settings.queue_timeout_s))
    timeout_s = max(0.0, min(queue_default, runtime.open_deadline - time.monotonic()))
    status = acquire_slot_cancellable(adapter._slots, timeout_s, exchange.sink.client_gone)
    if status != "ok":
        if status == "timeout":
            model, req_id = fail_context(exchange.request, exchange.headers, adapter.host)
            adapter._fail(exchange.sink, 503, "overloaded", "passthrough backend is saturated", model=model, request_id=req_id)
        else:
            latch_client_gone(exchange.sink)
        return
    runtime.slot_tracker.acquire()
    try:
        with adapter._lock:
            adapter._active += 1
        try:
            runtime.watcher.start()
            try:
                if runtime.open_response():
                    runtime.respond()
            except PreSendTransientError:
                if runtime.retry_allowed() or getattr(exchange.sink, "scope", None) is not None:
                    raise
                raise OSError("upstream failure after possible delivery") from None
            except Exception as error:
                if not isinstance(error, type(adapter._client_gone_exc())):
                    raise
                runtime.trigger_client_gone()
        finally:
            try:
                runtime.close()
            finally:
                with adapter._lock:
                    adapter._active -= 1
    finally:
        try:
            adapter._slots.release()
        finally:
            runtime.slot_tracker.release()
