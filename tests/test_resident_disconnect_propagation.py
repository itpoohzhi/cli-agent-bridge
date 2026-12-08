from __future__ import annotations

import threading

import pytest

from core.stdio_resident.disconnect_guard import (
    CLIENT_DISCONNECTED_CODE,
    check_cancel_event,
    emit_sse_or_raise,
    is_client_disconnected_error,
    raise_client_disconnected,
    tick_keepalive_or_raise,
    wrap_keepalive_or_raise,
)
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.sse_error_bridge import SseErrorContext, handle_sse_stream_exception


class _FakeLease:
    def __init__(self) -> None:
        self.failures: list[BaseException] = []
        self.discards: list[str] = []

    def record_failure(self, exc: BaseException) -> None:
        self.failures.append(exc)

    def record_discard(self, reason: str) -> None:
        self.discards.append(reason)


class _FakeHandler:
    def __init__(self) -> None:
        self._client_write_dead = False


def _ctx(lease: _FakeLease, handler: _FakeHandler, log_lines: list[str]) -> SseErrorContext:
    return SseErrorContext(
        handler=handler,
        lease=lease,
        emit=lambda frame: True,
        stream_error_frame=lambda message, **kwargs: message,
        log_fn=log_lines.append,
    )


def _client_exc(code: str) -> ResidentStreamError:
    return ResidentStreamError("x", code=code)


def test_is_client_disconnected_error_matches_code() -> None:
    assert is_client_disconnected_error(_client_exc(CLIENT_DISCONNECTED_CODE)) is True
    assert is_client_disconnected_error(_client_exc("invalid_upstream_encoding")) is False
    assert is_client_disconnected_error(RuntimeError("boom")) is False


def test_raise_client_disconnected_code() -> None:
    with pytest.raises(ResidentStreamError) as exc_info:
        raise_client_disconnected()
    assert getattr(exc_info.value, "code", None) == CLIENT_DISCONNECTED_CODE


def test_emit_sse_or_raise_none_writer() -> None:
    assert emit_sse_or_raise(None, "payload") is False


def test_emit_sse_or_raise_false_raises() -> None:
    def _writer(payload: str) -> object:
        return False

    with pytest.raises(ResidentStreamError) as exc_info:
        emit_sse_or_raise(_writer, "payload")
    assert getattr(exc_info.value, "code", None) == CLIENT_DISCONNECTED_CODE


def test_emit_sse_or_raise_true_no_raise() -> None:
    calls: list[str] = []

    def _writer(payload: str) -> object:
        calls.append(payload)
        return True

    assert emit_sse_or_raise(_writer, "payload") is True
    assert calls == ["payload"]


def test_emit_sse_or_raise_detached_false_no_raise() -> None:
    def _writer(payload: str) -> object:
        return False

    assert emit_sse_or_raise(_writer, "payload", detached=True) is True


def test_tick_keepalive_or_raise_none_returns_last_hb() -> None:
    assert tick_keepalive_or_raise(None, 100.0, 50.0, 10.0) == 50.0


def test_tick_keepalive_or_raise_false_raises_when_due() -> None:
    def _keepalive() -> object:
        return False

    with pytest.raises(ResidentStreamError) as exc_info:
        tick_keepalive_or_raise(_keepalive, 100.0, 50.0, 10.0)
    assert getattr(exc_info.value, "code", None) == CLIENT_DISCONNECTED_CODE


def test_tick_keepalive_or_raise_detached_false_no_raise() -> None:
    def _keepalive() -> object:
        return False

    assert tick_keepalive_or_raise(_keepalive, 100.0, 50.0, 10.0, detached=True) == 100.0


def test_tick_keepalive_or_raise_before_interval_does_not_call() -> None:
    calls = 0

    def _keepalive() -> object:
        nonlocal calls
        calls += 1
        return True

    result = tick_keepalive_or_raise(_keepalive, 55.0, 50.0, 10.0)
    assert result == 50.0
    assert calls == 0


def test_tick_keepalive_or_raise_after_interval_returns_now() -> None:
    def _keepalive() -> object:
        return True

    assert tick_keepalive_or_raise(_keepalive, 100.0, 50.0, 10.0) == 100.0


def test_wrap_keepalive_or_raise_none_returns_none() -> None:
    assert wrap_keepalive_or_raise(None) is None


def test_wrap_keepalive_or_raise_false_raises() -> None:
    def _keepalive() -> object:
        return False

    wrapped = wrap_keepalive_or_raise(_keepalive)
    assert wrapped is not None
    with pytest.raises(ResidentStreamError) as exc_info:
        wrapped()
    assert getattr(exc_info.value, "code", None) == CLIENT_DISCONNECTED_CODE


def test_wrap_keepalive_or_raise_detached_false_no_raise() -> None:
    def _keepalive() -> object:
        return False

    wrapped = wrap_keepalive_or_raise(_keepalive, detached=True)
    assert wrapped is not None
    assert wrapped() is False


def test_wrap_keepalive_or_raise_truthy_coerces_to_bool() -> None:
    def _keepalive() -> object:
        return "ok"

    wrapped = wrap_keepalive_or_raise(_keepalive)
    assert wrapped is not None
    assert wrapped() is True


def test_check_cancel_event_none_silent() -> None:
    check_cancel_event(None)


def test_check_cancel_event_unset_silent() -> None:
    ctx = {"cancel_event": threading.Event()}
    check_cancel_event(ctx)


def test_check_cancel_event_set_raises() -> None:
    ev = threading.Event()
    ev.set()
    ctx = {"cancel_event": ev}
    with pytest.raises(ResidentStreamError) as exc_info:
        check_cancel_event(ctx)
    assert getattr(exc_info.value, "code", None) == CLIENT_DISCONNECTED_CODE


def test_check_cancel_event_missing_key_silent() -> None:
    check_cancel_event({})


def test_check_cancel_event_non_event_value_silent() -> None:
    check_cancel_event({"cancel_event": "not-an-event"})


def test_handle_sse_stream_exception_client_disconnected_dead_path() -> None:
    handler = _FakeHandler()
    lease = _FakeLease()
    log_lines: list[str] = []
    ctx = _ctx(lease, handler, log_lines)
    emit_calls: list[str] = []
    ctx = SseErrorContext(
        handler=handler,
        lease=lease,
        emit=emit_calls.append,
        stream_error_frame=lambda message, **kwargs: message,
        log_fn=log_lines.append,
    )

    result = handle_sse_stream_exception(_client_exc(CLIENT_DISCONNECTED_CODE), 1, ctx)

    assert result is True
    assert handler._client_write_dead is True
    assert lease.discards == ["client_disconnected"]
    assert lease.failures == []
    assert emit_calls == []


def test_handle_sse_stream_exception_already_dead_suppresses() -> None:
    handler = _FakeHandler()
    handler._client_write_dead = True
    lease = _FakeLease()
    log_lines: list[str] = []
    ctx = _ctx(lease, handler, log_lines)

    result = handle_sse_stream_exception(RuntimeError("boom"), 1, ctx)

    assert result is True
    assert lease.discards == ["client_disconnected"]
    assert lease.failures == []


def test_handle_sse_stream_exception_regular_error_records_failure() -> None:
    handler = _FakeHandler()
    lease = _FakeLease()
    log_lines: list[str] = []
    ctx = _ctx(lease, handler, log_lines)

    result = handle_sse_stream_exception(_client_exc("invalid_upstream_encoding"), 1, ctx)

    assert result is True
    assert len(lease.failures) == 1
    assert isinstance(lease.failures[0], ResidentStreamError)
    assert lease.discards == []
