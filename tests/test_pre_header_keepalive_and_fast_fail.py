"""Deterministic unit tests for pre-header keepalive and dead-child fast-fail."""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import pytest

from adapters.stdio_resident_delta import _build_header_safe_keepalive
from core.claude_p_sse_policy import ClaudeSsePolicyConfig, SseStreamState
from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate
from core.stdio_resident.process_io import TIMEOUT
from core.stdio_resident.resident_poll_slice import (
    effective_pre_header_keepalive_enabled,
    read_next_with_poll_slice,
)
from core.stdio_resident.runtime_types import ResidentStreamError


class _FakeProc:
    def __init__(self, rc: int | None = 1) -> None:
        self.rc = rc
        self.poll_calls = 0

    def poll(self) -> int | None:
        self.poll_calls += 1
        return self.rc


class _FakeHandle:
    def __init__(self, alive_seq: list[bool], proc: _FakeProc) -> None:
        self._alive_seq = list(alive_seq)
        self.proc = proc

    def is_alive(self) -> bool:
        if self._alive_seq:
            return self._alive_seq.pop(0)
        return False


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


def _make_gate(
    handler: _FakeHandler,
    *,
    defer_zc_headers: bool,
    defer_routed_headers: bool,
    initial_frame_fn: Any = None,
) -> ZeroCanonSseHeaderGate:
    return ZeroCanonSseHeaderGate(
        handler=handler,
        ctx={},
        managed_turn=None,
        trace_headers=(),
        pruned=("", None),
        defer_zc_headers=defer_zc_headers,
        initial_frame_fn=initial_frame_fn,
        defer_routed_headers=defer_routed_headers,
    )


def test_dead_child_fast_fail_reaps_zombie_and_skips_keepalive() -> None:
    """Scenario 1: dead child triggers proc.poll(), raises ResidentStreamError <= 5s, 0 keepalive ticks."""
    proc = _FakeProc(rc=137)
    handle = _FakeHandle([True, False], proc)
    ka_ticks = 0
    clock = [0.0]

    def _now() -> float:
        return clock[0]

    def _read_next(_h: Any, _step: float) -> tuple[str, Any]:
        clock[0] += 20.0
        return TIMEOUT, None

    def _keepalive() -> bool:
        nonlocal ka_ticks
        ka_ticks += 1
        return True

    started = time.monotonic()
    with pytest.raises(ResidentStreamError) as exc_info:
        read_next_with_poll_slice(
            _read_next,
            handle,
            timeout_s=120.0,
            keepalive=_keepalive,
            keepalive_interval_s=15.0,
            now_fn=_now,
            environ={"BRIDGE_RESIDENT_POLL_SLICE_ENABLED": "1", "BRIDGE_RESIDENT_POLL_SLICE_S": "0.1"},
        )
    elapsed = time.monotonic() - started

    assert elapsed <= 5.0
    assert exc_info.value.code == "resident_process_exited"
    assert proc.poll_calls == 1
    assert ka_ticks == 0


def test_zero_canon_fail_closed_never_emits_early_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario 2: Zero-Canon deferred headers never allow pre-header keepalive 200."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _FakeHandler()
    gate = _make_gate(handler, defer_zc_headers=True, defer_routed_headers=True)
    gate.mark_post_dispatch_live(lambda: True)

    assert gate.allow_keepalive() is False
    assert handler.responses == []
    assert handler._headers_already_sent is False


def test_pre_dispatch_error_sends_502_or_503_without_early_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 3: before post_dispatch, allow_keepalive is False and pre-stream error sends 502/503."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _FakeHandler()
    lease = _FakeLease()
    gate = _make_gate(handler, defer_zc_headers=False, defer_routed_headers=True)

    assert gate.allow_keepalive() is False
    assert handler.responses == []

    handled = gate.handle_pre_stream_error(
        ResidentStreamError("upstream exited", code="resident_process_exited"),
        lease,
    )
    assert handled is True
    assert gate.failed_closed is True
    assert handler._response_status in (502, 503)
    assert 200 not in handler.responses
    assert len(lease.failures) == 1


def test_flag_false_zero_byte_difference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario 4: default/false flag keeps allow_keepalive() == False with 0 bytes written."""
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


def test_five_signal_predicate_and_pre_header_live_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 5: 5-signal predicate emits 200 + X-Bridge-Keepalive-Mode without initial_frame_fn."""
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)

    initial_calls = 0

    def _initial_frame() -> bool:
        nonlocal initial_calls
        initial_calls += 1
        return True

    handler_dead = _FakeHandler()
    gate_dead = _make_gate(
        handler_dead,
        defer_zc_headers=False,
        defer_routed_headers=True,
        initial_frame_fn=_initial_frame,
    )
    gate_dead.mark_post_dispatch_live(lambda: False)
    assert gate_dead.allow_keepalive() is False
    assert handler_dead.responses == []
    assert initial_calls == 0

    handler_live = _FakeHandler()
    gate_live = _make_gate(
        handler_live,
        defer_zc_headers=False,
        defer_routed_headers=True,
        initial_frame_fn=_initial_frame,
    )
    gate_live.mark_post_dispatch_live(lambda: True)
    assert gate_live.allow_keepalive() is True
    assert handler_live.responses == [200]
    assert handler_live._headers_already_sent is True
    assert ("Content-Type", "text/event-stream") in handler_live.headers_list
    assert ("X-Bridge-Keepalive-Mode", "pre-header-live") in handler_live.headers_list
    assert initial_calls == 0
    assert gate_live.allow_keepalive() is True
    assert handler_live.responses == [200]


def test_killswitch_file_disables_pre_header_keepalive_without_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scenario 6: creating BRIDGE_KEEPALIVE_KILLSWITCH_PATH immediately disables pre-header keepalive."""
    ks_path = tmp_path / "keepalive.killswitch"
    env = {
        "BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED": "true",
        "BRIDGE_KEEPALIVE_KILLSWITCH_PATH": str(ks_path),
    }
    monkeypatch.setenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", str(ks_path))

    assert effective_pre_header_keepalive_enabled(env) is True

    ks_path.write_text("stop", encoding="utf-8")
    assert effective_pre_header_keepalive_enabled(env) is False

    handler = _FakeHandler()
    gate = _make_gate(handler, defer_zc_headers=False, defer_routed_headers=True)
    gate.mark_post_dispatch_live(lambda: True)
    assert gate.allow_keepalive() is False
    assert handler.responses == []


def test_delta_keepalive_delegates_to_gate_and_sse_stream_state_policy() -> None:
    """Scenario 7: _build_header_safe_keepalive delegates to gate.allow_keepalive(); SseStreamState policy."""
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

    cfg_default = ClaudeSsePolicyConfig.from_env({})
    cfg_enabled = ClaudeSsePolicyConfig.from_env(
        {"BRIDGE_CLAUDE_P_PRE_HEADER_KEEPALIVE_ENABLED": "true"}
    )
    assert cfg_default.pre_header_keepalive_enabled is False
    assert cfg_default.queue_overload_action == "fail_503"
    assert cfg_enabled.pre_header_keepalive_enabled is True
    assert cfg_enabled.queue_overload_action == "fail_503"

    state = SseStreamState()
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=True) is False
    assert state.queue_wait_decision(cfg_enabled.pre_header_wait_s + 1.0, cfg_enabled) == "fail_503"

    state.enter_post_dispatch_live()
    assert state.phase == "post_dispatch_live"
    assert state.headers_sent is False
    assert state.should_emit_keepalive(cfg=cfg_default, child_alive=True) is False
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=False) is False
    assert state.should_emit_keepalive(cfg=None, child_alive=True) is False
    assert state.should_emit_keepalive(cfg=cfg_enabled, child_alive=True) is True

    state.mark_headers_sent()
    assert state.should_emit_keepalive(cfg=cfg_default, child_alive=False) is True
