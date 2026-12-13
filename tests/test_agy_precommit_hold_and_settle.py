"""Runtime-тесты precommit hold ceiling (RW-003) и fail-closed settle (RW-002)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

from core import tool_emulation
from core.tool_turn_settle_policy import ToolTurnSettleConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from agy_runtime.sse_body_runner import _SseBodyRunner  # noqa: E402
from agy_runtime.stream_delivery_fsm import DeliveryPhase, initial_delivery_state  # noqa: E402

_SERVER_MOD_NAME = "_test_agy_bridge_server_mod"


class _Frag(NamedTuple):
    channel: str
    value: str

    @property
    def text(self) -> str:
        return self.value


class _FakeClock:
    def __init__(self, start_s: float = 1.0) -> None:
        self.now_s = start_s

    def monotonic(self) -> float:
        return self.now_s

    def advance(self, delta_s: float) -> None:
        self.now_s += delta_s


class _FakeBuffer:
    def __init__(self) -> None:
        self.staged: list[_Frag] = []
        self.commit_count = 0
        self.rolled_back = False

    def stage_fragment(self, value: str, channel: str = "content") -> None:
        self.staged.append(_Frag(channel, value))

    def commit_fragments(self) -> list[_Frag]:
        self.commit_count += 1
        out = list(self.staged)
        self.staged.clear()
        return out

    def rollback_uncommitted(self) -> None:
        self.rolled_back = True
        self.staged.clear()


class _FakeLedger:
    def __init__(self) -> None:
        self._active = -1
        self.client_delivery_reconciled = True

    def should_forward_step(self, step_index: Any) -> bool:
        return True

    def mark_step_completed(self, idx: int) -> None:
        self._active = idx


class _FakeStreamState:
    def __init__(self, tool_turn: Any = None) -> None:
        self.buffer = _FakeBuffer()
        self.ledger = _FakeLedger()
        self.tool_turn = tool_turn
        self.emitted_content = False
        self.emitted_reasoning_or_tool = False
        self.emitted_text: list[str] = []
        self.emitted_reasoning: list[str] = []
        self.emitted_calls: list[Any] = []
        self.emitted_traces: list[dict[str, Any]] = []

    def commit(self) -> bool:
        return True

    def on_text(self, value: str) -> bool:
        self.emitted_text.append(value)
        self.emitted_content = True
        return True

    def on_reasoning(self, value: str) -> bool:
        self.emitted_reasoning.append(value)
        self.emitted_reasoning_or_tool = True
        return True

    def on_calls(self, calls: Any) -> bool:
        self.emitted_calls.append(calls)
        self.emitted_reasoning_or_tool = True
        return True

    def on_tool_trace(self, event: dict[str, Any]) -> bool:
        self.emitted_traces.append(event)
        return True


def _load_agy_server() -> Any:
    if _SERVER_MOD_NAME in sys.modules:
        return sys.modules[_SERVER_MOD_NAME]
    spec = importlib.util.spec_from_file_location(_SERVER_MOD_NAME, BRIDGE_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_SERVER_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_runner(
    clock: _FakeClock, *, progressive: bool = True, tool_turn: Any = None
) -> tuple[_SseBodyRunner, _FakeStreamState]:
    runner = _SseBodyRunner.__new__(_SseBodyRunner)
    fake_state = _FakeStreamState(tool_turn=tool_turn)
    setattr(runner, "s", cast(Any, fake_state))
    runner.time = clock
    runner.progressive = progressive
    runner.buffering = False
    runner.stop = None
    runner._direct_finalize = False
    runner._delivery_seq = 0
    runner._turn_started_at = clock.monotonic()
    runner._ttft_ms = None
    runner._pending_traces = []
    runner.delivery_fsm = initial_delivery_state(
        progressive=progressive,
        precommit_started_ms=clock.monotonic() * 1000,
        max_precommit_hold_ms=15000.0,
    )
    runner.expired = lambda: False
    runner.cancelled = lambda: False
    runner._note_progress = lambda *a, **kw: None
    return runner, fake_state


def _make_tool_turn_tracker(server_mod: Any, *, fail_closed: bool, stall_timeout_s: float = 5.0) -> Any:
    cfg = ToolTurnSettleConfig(fail_closed_open_call=fail_closed, stall_timeout_s=stall_timeout_s)
    schema = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]

    def _ok(*_args: Any, **_kwargs: Any) -> bool:
        return True

    tracker = server_mod._ToolTurn(schema, _ok, _ok, _ok)
    tracker._settle_cfg = cfg
    return tracker


def _feed_tracker(tracker: Any, chunk: str) -> None:
    for method_name in ("feed", "on_text", "consume", "process_text"):
        fn = getattr(tracker, method_name, None)
        if callable(fn):
            fn(chunk)
            return
    raise AssertionError("ToolTurnTracker has no feed/on_text method")


@pytest.mark.parametrize("trigger", ["stage", "trace"])
def test_sse_body_runner_precommit_hold_flushes_and_transitions_to_live(trigger: str) -> None:
    """RW-003: превышение max_precommit_hold_ms сбрасывает буфер и переводит FSM в LIVE."""
    clock = _FakeClock(start_s=1.0)
    runner, fake_state = _make_runner(clock, progressive=True)
    fake_state.buffer.stage_fragment("buffered precommit", "content")
    ev0 = {"type": "tool_result", "name": "read_file", "step_index": 0}
    assert runner.stage("   ") is True
    assert runner.trace(ev0) is True
    assert runner.delivery_fsm.phase is DeliveryPhase.PRECOMMIT
    assert fake_state.emitted_traces == [] and fake_state.buffer.commit_count == 0

    clock.advance(16.0)
    if trigger == "stage":
        assert runner.stage("   ") is True
    else:
        ev1 = {"type": "tool_result", "name": "read_file", "step_index": 1}
        assert runner.trace(ev1) is True
        assert ev1 in fake_state.emitted_traces
    assert runner.delivery_fsm.phase is DeliveryPhase.LIVE
    assert runner.delivery_fsm.wire_committed is True
    assert fake_state.buffer.commit_count >= 1
    assert "buffered precommit" in "".join(fake_state.emitted_text)
    assert ev0 in fake_state.emitted_traces


def test_fail_closed_settle_blocks_partial_dispatch_in_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-002: fail_closed_open_call=True блокирует partial dispatch при зависшем open tool_call."""
    server_mod = _load_agy_server()
    clock = _FakeClock(start_s=100.0)
    monkeypatch.setattr(server_mod, "time", clock)
    if hasattr(server_mod, "tool_turn_helpers") and hasattr(server_mod.tool_turn_helpers, "time"):
        monkeypatch.setattr(server_mod.tool_turn_helpers, "time", clock)
    open_tag = tool_emulation.TOOL_CALL_OPEN
    close_tag = getattr(tool_emulation, "TOOL_CALL_CLOSE", "</tool_call>")
    valid_json = json.dumps({"name": "read_file", "arguments": {"path": "a.py"}})
    staged_calls = json.dumps([{"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}])

    tracker = _make_tool_turn_tracker(server_mod, fail_closed=True, stall_timeout_s=5.0)
    _feed_tracker(tracker, f"{open_tag}{valid_json}{close_tag}")
    _feed_tracker(tracker, f'{open_tag}{{"name": "read_file", "arguments": {{')
    runner, fake_state = _make_runner(clock, progressive=False, tool_turn=tracker)
    fake_state.buffer.stage_fragment(staged_calls, "tool_calls")

    clock.advance(10.0)
    dec = tracker.settle_decision()
    assert dec.action == "stall_error" and dec.dispatch_allowed is False
    assert dec.error_kind == "stalled_tool_call" and tracker.error
    assert runner.drain() is True
    assert fake_state.emitted_calls == [] and fake_state.buffer.rolled_back is True

    tracker2 = _make_tool_turn_tracker(server_mod, fail_closed=True, stall_timeout_s=5.0)
    _feed_tracker(tracker2, f"{open_tag}{valid_json}{close_tag}")
    _feed_tracker(tracker2, f'{open_tag}{{"name": "read_file", "arguments": {{')
    runner2, fake_state2 = _make_runner(clock, progressive=False, tool_turn=tracker2)
    fake_state2.buffer.stage_fragment(staged_calls, "tool_calls")
    clock.advance(10.0)
    assert runner2.drain() is True
    assert fake_state2.emitted_calls == [] and fake_state2.buffer.rolled_back is True
    assert tracker2.error and "stalled_tool_call" in tracker2.error
