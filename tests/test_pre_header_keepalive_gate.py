"""Unit tests for ZeroCanonSseHeaderGate and _build_header_safe_keepalive."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.stdio_resident_delta import _build_header_safe_keepalive, _emulate_tools_setup
from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate
from core.stdio_resident.runtime_types import ResidentStreamError


class _FakeHandler:
    def __init__(self) -> None:
        self.responses: list[int] = []
        self.headers_list: list[tuple[str, str]] = []
        self.end_headers_called = 0
        self.sent_json: list[tuple[int, Any]] = []
        self.wfile = io.BytesIO()
        self._response_status: int | None = None
        self._headers_already_sent = False
        self._client_write_dead = False
        self.close_connection = False
        self.headers: dict[str, str] = {}
        self._sse_header_gate: Any = None

    def send_response(self, status: int, message: str | None = None) -> None:
        self.responses.append(status)

    def send_header(self, key: str, value: str) -> None:
        self.headers_list.append((key, value))

    def end_headers(self) -> None:
        self.end_headers_called += 1

    def _send(self, status: int, body: Any) -> None:
        self.sent_json.append((status, body))
        self.responses.append(status)
        self._response_status = status


class _FakeLease:
    def __init__(self) -> None:
        self.failures: list[BaseException] = []

    def record_failure(self, exc: BaseException) -> None:
        self.failures.append(exc)


def _make_gate(handler: _FakeHandler, *, defer_zc_headers: bool, defer_routed_headers: bool, initial_frame_fn: Any = None) -> ZeroCanonSseHeaderGate:
    return ZeroCanonSseHeaderGate(handler=handler, ctx={}, managed_turn=None, trace_headers=(), pruned=("", None), defer_zc_headers=defer_zc_headers, initial_frame_fn=initial_frame_fn, defer_routed_headers=defer_routed_headers)


def test_zero_canon_fail_closed_never_emits_early_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-Canon deferred headers never allow pre-header keepalive 200."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _FakeHandler()
    gate = _make_gate(handler, defer_zc_headers=True, defer_routed_headers=True)
    gate.mark_post_dispatch_live(lambda: True)
    assert gate.allow_keepalive() is False
    assert handler.responses == []
    assert handler._headers_already_sent is False


def test_pre_dispatch_error_sends_502_or_503_without_early_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before post_dispatch, allow_keepalive is False and pre-stream error sends 502/503."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _FakeHandler()
    lease = _FakeLease()
    gate = _make_gate(handler, defer_zc_headers=False, defer_routed_headers=True)
    assert gate.allow_keepalive() is False
    assert handler.responses == []
    handled = gate.handle_pre_stream_error(ResidentStreamError("upstream exited", code="resident_process_exited"), lease)
    assert handled is True
    assert gate.failed_closed is True
    assert handler._response_status in (502, 503)
    assert 200 not in handler.responses
    assert len(lease.failures) == 1


def test_flag_false_zero_byte_difference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default/false flag keeps allow_keepalive() == False with 0 bytes written."""
    monkeypatch.delenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler_default = _FakeHandler()
    gate_default = _make_gate(handler_default, defer_zc_headers=False, defer_routed_headers=True)
    gate_default.mark_post_dispatch_live(lambda: True)
    assert gate_default.allow_keepalive() is False
    assert handler_default.responses == []
    assert handler_default.wfile.getvalue() == b""

    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "false")
    handler_false = _FakeHandler()
    gate_false = _make_gate(handler_false, defer_zc_headers=False, defer_routed_headers=True)
    gate_false.mark_post_dispatch_live(lambda: True)
    assert gate_false.allow_keepalive() is False
    assert handler_false.responses == []
    assert handler_false.wfile.getvalue() == b""


def test_five_signal_predicate_and_pre_header_live_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """5-signal predicate emits 200 + X-Bridge-Keepalive-Mode without initial_frame_fn."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    initial_calls = 0

    def _initial_frame() -> bool:
        nonlocal initial_calls
        initial_calls += 1
        return True

    handler_dead = _FakeHandler()
    gate_dead = _make_gate(handler_dead, defer_zc_headers=False, defer_routed_headers=True, initial_frame_fn=_initial_frame)
    gate_dead.mark_post_dispatch_live(lambda: False)
    assert gate_dead.allow_keepalive() is False
    assert handler_dead.responses == []
    assert initial_calls == 0

    handler_live = _FakeHandler()
    gate_live = _make_gate(handler_live, defer_zc_headers=False, defer_routed_headers=True, initial_frame_fn=_initial_frame)
    gate_live.mark_post_dispatch_live(lambda: True)
    assert gate_live.allow_keepalive() is True
    assert handler_live.responses == [200]
    assert handler_live._headers_already_sent is True
    assert ("Content-Type", "text/event-stream") in handler_live.headers_list
    assert ("X-Bridge-Keepalive-Mode", "pre-header-live") in handler_live.headers_list
    assert initial_calls == 0
    assert gate_live.allow_keepalive() is True
    assert handler_live.responses == [200]


def test_killswitch_file_disables_gate_without_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Creating BRIDGE_KEEPALIVE_KILLSWITCH_PATH immediately disables gate.allow_keepalive()."""
    ks_path = tmp_path / "keepalive.killswitch"
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", str(ks_path))
    ks_path.write_text("stop", encoding="utf-8")
    handler = _FakeHandler()
    gate = _make_gate(handler, defer_zc_headers=False, defer_routed_headers=True)
    gate.mark_post_dispatch_live(lambda: True)
    assert gate.allow_keepalive() is False
    assert handler.responses == []


def test_delta_keepalive_delegates_to_gate() -> None:
    """_build_header_safe_keepalive delegates to gate.allow_keepalive()."""
    class _FakeGate:
        def __init__(self, allow: bool) -> None:
            self.allow = allow
            self.calls = 0

        def allow_keepalive(self) -> bool:
            self.calls += 1
            return self.allow

    def writer(_k: str, _v: str) -> bool:
        return True

    handler_blocked = _FakeHandler()
    gate_blocked = _FakeGate(False)
    handler_blocked._sse_header_gate = gate_blocked
    ka_blocked = _build_header_safe_keepalive(handler_blocked, writer)
    assert ka_blocked is not None
    assert ka_blocked() is True
    assert gate_blocked.calls == 1
    assert handler_blocked.wfile.getvalue() == b""

    handler_open = _FakeHandler()
    gate_open = _FakeGate(True)
    handler_open._sse_header_gate = gate_open
    ka_open = _build_header_safe_keepalive(handler_open, writer)
    assert ka_open is not None
    assert ka_open() is True
    assert gate_open.calls == 1
    assert handler_open.wfile.getvalue() == b": keepalive\n\n"


def test_delta_keepalive_gate_without_allow_keepalive_fails_closed() -> None:
    """_build_header_safe_keepalive fails closed when gate lacks allow_keepalive."""
    def writer(_k: str, _v: str) -> bool:
        return True

    handler = _FakeHandler()
    handler._headers_already_sent = True
    handler._sse_header_gate = object()
    ka = _build_header_safe_keepalive(handler, writer)
    assert ka is not None
    assert ka() is True
    assert handler.wfile.getvalue() == b""


def test_emulate_tools_setup_plain_flag_off_returns_none_keepalive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain non-emulated turns return None keepalive and 0 bytes when flag is 0."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "0")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)

    def writer(_k: str, _v: str) -> bool:
        return True

    handler = _FakeHandler()
    handler._headers_already_sent = True
    adapter = SimpleNamespace(_config=SimpleNamespace(max_turn_output_bytes=4096))
    ctx: Any = SimpleNamespace(handler=handler, keepalive=None, terminal_validator=None, emulate_tools=False)
    got_writer, got_validator, got_ka = _emulate_tools_setup(adapter, ctx, writer)
    assert got_writer is writer
    assert got_validator is None
    assert got_ka is None
    assert handler.wfile.getvalue() == b""
