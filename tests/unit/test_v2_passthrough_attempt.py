"""Консервативный fence доставки и cleanup физической passthrough-попытки."""

from __future__ import annotations

import asyncio
import http.client
from unittest.mock import Mock

import pytest

from core import passthrough_adapter_runtime as runtime
from core.backend_adapter import PreSendTransientError
from core.liveness_signals import FLAG_VIA_STREAM
from core.v2_attempt import SlotTracker
from tests.unit._passthrough_tool_branches import (
    adapter as adapter,
    http_response,
    isolated_env as isolated_env,
)
from tests.unit._passthrough_tool_sink import _CollectSink


class _RetrySink(_CollectSink):
    accepts_presend_errors = True


def _assert_released(adapter, tracker: SlotTracker) -> None:
    assert tracker.leaked_total == 0
    assert adapter.active_count() == 0
    for _ in range(adapter.max_concurrent):
        assert adapter._slots.acquire(blocking=False)
    for _ in range(adapter.max_concurrent):
        adapter._slots.release()


@pytest.mark.parametrize("connected", [False, True])
def test_only_not_sent_allows_retry(adapter, monkeypatch, connected: bool) -> None:
    tracker = SlotTracker()
    monkeypatch.setattr(runtime, "SlotTracker", lambda: tracker)
    sink = _RetrySink()
    fail_io = Mock()
    monkeypatch.setattr(adapter, "_fail_io", fail_io)
    error = PreSendTransientError("transport unavailable")

    def open_response(_adapter, _sink, _slide, _transport, controls):
        assert tracker.active_slots == 1
        if connected:
            controls[1](Mock())
        raise error

    opened = Mock(side_effect=open_response)
    monkeypatch.setattr(runtime.passthrough_precommit, "open_response", opened)
    exchange = runtime.PassthroughRequest(
        path="/v1/chat/completions", raw_body=b"{}", request={}, headers={}, sink=sink,
    )
    retries = 0
    try:
        runtime.handle_request(adapter, exchange)
    except PreSendTransientError as caught:
        assert caught is error
        retries += 1
    assert retries == (0 if connected else 1)
    assert fail_io.call_count == (1 if connected else 0)
    assert opened.call_count == 1
    _assert_released(adapter, tracker)


@pytest.mark.parametrize("error", [
    EOFError("post-send EOF"), http.client.RemoteDisconnected("EOF"),
    ValueError("invalid response"), asyncio.CancelledError(),
    PreSendTransientError("late transport failure"),
])
def test_post_send_errors_never_retry_and_release_slot(adapter, monkeypatch, error) -> None:
    tracker = SlotTracker()
    monkeypatch.setattr(runtime, "SlotTracker", lambda: tracker)
    monkeypatch.setattr(adapter, "_fail_io", Mock())
    response = http_response(200, [("Content-Type", "application/json")])
    connection = Mock()
    monkeypatch.setattr(
        runtime.passthrough_precommit, "open_response", Mock(return_value=(connection, response)),
    )
    respond = Mock(side_effect=error)
    monkeypatch.setattr(adapter, "_respond", respond)
    released = Mock()
    monkeypatch.setattr(adapter._pool, "release_connection", released)
    exchange = runtime.PassthroughRequest(
        path="/v1/chat/completions", raw_body=b"{}", request={}, headers={}, sink=_RetrySink(),
    )
    with pytest.raises(BaseException) as raised:
        runtime.handle_request(adapter, exchange)
    caught = raised.value
    assert not isinstance(caught, PreSendTransientError)
    if isinstance(error, PreSendTransientError):
        assert isinstance(caught, OSError) and caught.__cause__ is None
        assert caught.__suppress_context__
    else:
        assert caught is error
    assert respond.call_count == 1
    assert respond.call_args.kwargs["reopen"] is None
    _assert_released(adapter, tracker)
    assert response.isclosed()
    released.assert_called_once()


def test_response_close_failure_still_releases_connection_and_slot(adapter, monkeypatch) -> None:
    tracker = SlotTracker()
    monkeypatch.setattr(runtime, "SlotTracker", lambda: tracker)
    response, connection = Mock(status=200), Mock()
    response.close.side_effect = ValueError("close failed")
    monkeypatch.setattr(
        runtime.passthrough_precommit, "open_response", Mock(return_value=(connection, response)),
    )
    monkeypatch.setattr(adapter, "_respond", Mock(return_value=False))
    released = Mock()
    monkeypatch.setattr(adapter._pool, "release_connection", released)
    exchange = runtime.PassthroughRequest(
        path="/v1/chat/completions", raw_body=b"{}", request={}, headers={}, sink=_RetrySink(),
    )
    with pytest.raises(ValueError, match="close failed"):
        runtime.handle_request(adapter, exchange)
    released.assert_called_once()
    _assert_released(adapter, tracker)


def test_slot_release_failure_still_releases_tracker(adapter, monkeypatch) -> None:
    tracker = SlotTracker()
    monkeypatch.setattr(runtime, "SlotTracker", lambda: tracker)
    real_error = ValueError("real upstream failure")
    response = http_response(200, [("Content-Type", "application/json")])
    monkeypatch.setattr(
        runtime.passthrough_precommit, "open_response", Mock(return_value=(Mock(), response)),
    )
    monkeypatch.setattr(adapter, "_respond", Mock(side_effect=real_error))
    monkeypatch.setattr(adapter._pool, "release_connection", Mock())
    semaphore = adapter._slots
    release_error = RuntimeError("slot release failed")

    def failing_release() -> None:
        semaphore.release()
        raise release_error

    monkeypatch.setattr(adapter, "_slots", Mock(
        acquire=semaphore.acquire, release=Mock(side_effect=failing_release),
    ))
    exchange = runtime.PassthroughRequest(
        path="/v1/chat/completions", raw_body=b"{}", request={}, headers={}, sink=_RetrySink(),
    )
    with pytest.raises(RuntimeError) as raised:
        runtime.handle_request(adapter, exchange)
    # Счётчик освобождён в finally, исходная ошибка не потеряна (сохранена в __context__).
    assert raised.value is release_error
    assert raised.value.__context__ is real_error
    assert tracker.leaked_total == 0
    assert adapter.active_count() == 0


def test_legacy_nonstream_cannot_reopen_after_eof(adapter, monkeypatch) -> None:
    monkeypatch.setenv(FLAG_VIA_STREAM, "1")
    tracker = SlotTracker()
    monkeypatch.setattr(runtime, "SlotTracker", lambda: tracker)
    response = http_response(200, [("Content-Type", "text/event-stream")])
    opened = Mock(return_value=(Mock(), response))
    monkeypatch.setattr(runtime.passthrough_precommit, "open_response", opened)
    monkeypatch.setattr(adapter._pool, "release_connection", Mock())
    respond = Mock(side_effect=EOFError("post-send EOF"))
    monkeypatch.setattr(adapter, "_respond", respond)
    exchange = runtime.PassthroughRequest(
        path="/v1/chat/completions", raw_body=b"{}", request={}, headers={}, sink=_CollectSink(),
    )
    with pytest.raises(EOFError):
        runtime.handle_request(adapter, exchange)
    assert respond.call_args.kwargs["reopen"] is None
    assert opened.call_count == 1
    assert opened.call_args.args[4][3] is True
    _assert_released(adapter, tracker)
