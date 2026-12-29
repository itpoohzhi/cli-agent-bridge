"""E2E и контрактные тесты автопродолжения commentary и диагностики empty_result."""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.exec_profile_codex_context import prepare_codex_v2_turn
from core.request_retry_resident import EmptyResultDiag, check_empty_terminal
from core.stdio_resident.codex_commentary_continue import (
    COMMENTARY_CONTINUE_PROMPT,
    should_dispatch_commentary_continuation,
    stream_with_commentary_continuation,
    strip_terminal_for_continuation,
)
from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_NO_STOP_DIRECTIVE,
    COMMENTARY_POLICY_ENV,
    CommentaryMode,
)
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_tool_suppression import SUPPRESSION_DEVELOPER_INSTRUCTIONS
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import ResidentStreamError, ResidentTurnOptions, _TurnState
from core.stdio_resident.runtime_wire import stream_driver_turn

_COMMENTARY_TEXT = "Продолжаю анализ и проверю оставшиеся файлы."
_FINAL_TEXT = "Анализ завершён: причина найдена и зафиксирована."


def _rpc_line(payload: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(is_stderr=False, line=json.dumps(payload, ensure_ascii=False) + "\n")


class _ScriptedCodexHandle:
    """Скриптовый resident handle для Codex app-server v2 (без подпроцессов и сети)."""

    def __init__(self, turn_scripts: list[Callable[[str, str], list[dict[str, object]]]]) -> None:
        self.generation: int = 0
        self.written_frames: list[dict[str, Any]] = []
        self._queue: deque[SimpleNamespace] = deque()
        self._scripts: deque[Callable[[str, str], list[dict[str, object]]]] = deque(turn_scripts)
        self._thread_seq: int = 0
        self._turn_seq: int = 0
        self._thread_id: str = ""

    def is_alive(self) -> bool:
        return True

    def write(self, data: bytes) -> None:
        frame: dict[str, Any] = json.loads(data.decode("utf-8"))
        self.written_frames.append(frame)
        method = frame.get("method")
        rid = frame.get("id")
        if method == "initialize":
            self._queue.append(_rpc_line({"jsonrpc": "2.0", "id": rid, "result": {"userAgent": "codex-test"}}))
        elif method == "thread/start":
            self._thread_seq += 1
            self._thread_id = f"thread-{self._thread_seq}"
            self._queue.append(_rpc_line({
                "jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": self._thread_id}},
            }))
        elif method == "turn/start":
            self._turn_seq += 1
            turn_id = f"turn-{self._turn_seq}"
            tid = str(frame.get("params", {}).get("threadId") or self._thread_id)
            self._queue.append(_rpc_line({
                "jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": turn_id}},
            }))
            self._queue.append(_rpc_line({
                "jsonrpc": "2.0", "method": "turn/started",
                "params": {"threadId": tid, "turn": {"id": turn_id}},
            }))
            if self._scripts:
                for ev in self._scripts.popleft()(tid, turn_id):
                    self._queue.append(_rpc_line(ev))

    def read_stdout_line(self, timeout_s: float = 1.0) -> SimpleNamespace | None:
        _ = timeout_s
        return self._queue.popleft() if self._queue else None

    def read_line(self, timeout_s: float = 1.0) -> SimpleNamespace | None:
        return self.read_stdout_line(timeout_s=timeout_s)

    def read_line_outcome(self, timeout_s: float = 1.0) -> tuple[str, SimpleNamespace | None]:
        return "LINE", self.read_stdout_line(timeout_s=timeout_s)


def _agent_turn(phase: str, text: str, *, item_id: str = "msg-1") -> Callable[[str, str], list[dict[str, object]]]:
    def _build(tid: str, turn_id: str) -> list[dict[str, object]]:
        return [
            {
                "jsonrpc": "2.0", "method": "item/agentMessage/delta",
                "params": {"threadId": tid, "turnId": turn_id, "itemId": item_id, "delta": text},
            },
            {
                "jsonrpc": "2.0", "method": "item/completed",
                "params": {
                    "threadId": tid, "turnId": turn_id,
                    "item": {"id": item_id, "type": "agentMessage", "phase": phase, "text": text},
                },
            },
            {
                "jsonrpc": "2.0", "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}},
            },
        ]

    return _build


def _run_stream(
    driver: CodexAppServerV2Driver,
    handle: _ScriptedCodexHandle,
    prompt: str = "Проверь модули.",
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[DecodedChunk], int]:
    dispatched = 0

    def _on_dispatched() -> None:
        nonlocal dispatched
        dispatched += 1

    ctx: dict[str, Any] = {
        "prompt": prompt,
        "extra_turn_context": {"suppress_builtin_tools": True},
        "timeouts": (2.0, 2.0),
    }
    if cancel_event is not None:
        ctx["cancel_event"] = cancel_event
    chunks = list(stream_driver_turn(driver, handle, SimpleNamespace(tools=[]), ctx, _on_dispatched))
    handle.generation = max(1, handle.generation)
    return chunks, dispatched


def _turn_start_frames(handle: _ScriptedCodexHandle) -> list[dict[str, Any]]:
    return [f for f in handle.written_frames if f.get("method") == "turn/start"]


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_dispatch_zero_continuations(
    monkeypatch: pytest.MonkeyPatch, mode: CommentaryMode
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, mode)
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([_agent_turn("commentary", _COMMENTARY_TEXT)])
    chunks, dispatched = _run_stream(driver, handle)

    assert dispatched == 1
    assert len(_turn_start_frames(handle)) == 1
    terminals = [c for c in chunks if c.is_terminal]
    assert len(terminals) == 1
    assert "".join(c.text for c in chunks) == _COMMENTARY_TEXT
    assert "commentary_continued" not in terminals[0].raw.get("_bridge_provenance", {})


def test_enforce_e2e_continues_once_and_emits_single_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    assert "<" not in COMMENTARY_CONTINUE_PROMPT and ">" not in COMMENTARY_CONTINUE_PROMPT
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([
        _agent_turn("commentary", _COMMENTARY_TEXT, item_id="msg-1"),
        _agent_turn("final_answer", _FINAL_TEXT, item_id="msg-2"),
    ])
    chunks, dispatched = _run_stream(driver, handle)

    starts = _turn_start_frames(handle)
    assert dispatched == 2
    assert len(starts) == 2
    assert starts[1]["params"]["input"] == [{"type": "text", "text": COMMENTARY_CONTINUE_PROMPT}]
    terminals = [c for c in chunks if c.is_terminal]
    assert len(terminals) == 1
    assert terminals[0] is chunks[-1]
    assert "".join(c.text for c in chunks) == _COMMENTARY_TEXT + _FINAL_TEXT
    continued_marks = [c for c in chunks if c.raw.get("_bridge_provenance", {}).get("commentary_continued") is True]
    assert len(continued_marks) == 1 and continued_marks[0].is_terminal is False


def test_enforce_hard_clamp_stops_after_single_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([
        _agent_turn("commentary", _COMMENTARY_TEXT, item_id="msg-1"),
        _agent_turn("commentary", _COMMENTARY_TEXT, item_id="msg-2"),
        _agent_turn("final_answer", "should-never-run", item_id="msg-3"),
    ])
    chunks, dispatched = _run_stream(driver, handle)

    assert dispatched == 2
    assert len(_turn_start_frames(handle)) == 2
    terminals = [c for c in chunks if c.is_terminal]
    assert len(terminals) == 1
    decision = terminals[0].raw.get("_bridge_provenance", {}).get("commentary_decision")
    assert decision == {
        "action": "stop",
        "reason": "continuation_cap_reached",
        "should_continue": False,
        "continuations_used": 1,
    }


def test_enforce_resets_continuations_used_on_fresh_user_turn_same_warm_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([
        _agent_turn("commentary", "Ход 1 commentary.", item_id="m1"),
        _agent_turn("final_answer", "Ход 1 финал.", item_id="m2"),
        _agent_turn("commentary", "Ход 2 commentary.", item_id="m3"),
        _agent_turn("final_answer", "Ход 2 финал.", item_id="m4"),
    ])

    chunks1, disp1 = _run_stream(driver, handle, prompt="Пользовательский запрос 1")
    first_thread_id = driver.protocol_state.thread_id
    chunks2, disp2 = _run_stream(driver, handle, prompt="Пользовательский запрос 2")

    assert disp1 == 2 and disp2 == 2
    assert driver.protocol_state.thread_id == first_thread_id
    assert len([f for f in handle.written_frames if f.get("method") == "thread/start"]) == 1
    assert len(_turn_start_frames(handle)) == 4
    assert "".join(c.text for c in chunks1) == "Ход 1 commentary.Ход 1 финал."
    assert "".join(c.text for c in chunks2) == "Ход 2 commentary.Ход 2 финал."


def test_enforce_suppresses_continuation_on_veto_tool_calls_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")

    # 1. Veto question / approval text
    driver_veto = CodexAppServerV2Driver()
    handle_veto = _ScriptedCodexHandle([_agent_turn("commentary", "Нужно подтверждение — применить?")])
    chunks_veto, disp_veto = _run_stream(driver_veto, handle_veto)
    assert disp_veto == 1 and len(_turn_start_frames(handle_veto)) == 1
    assert sum(1 for c in chunks_veto if c.is_terminal) == 1

    # 2. Emulated tool_call XML suppresses continuation
    driver_tc = CodexAppServerV2Driver()
    tool_text = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'
    handle_tc = _ScriptedCodexHandle([_agent_turn("commentary", tool_text)])
    _, disp_tc = _run_stream(driver_tc, handle_tc)
    assert disp_tc == 1 and len(_turn_start_frames(handle_tc)) == 1

    # 3. Direct collaborator check for chunk.tool_calls and cancelled=True
    continue_chunk = DecodedChunk(
        is_terminal=True,
        raw={"_bridge_provenance": {"commentary_decision": {"action": "continue_once", "should_continue": True}}},
    )
    assert should_dispatch_commentary_continuation(
        continue_chunk, continuations_sent=0, has_tool_calls=False, cancelled=False
    ) is True
    assert should_dispatch_commentary_continuation(
        continue_chunk, continuations_sent=0, has_tool_calls=True, cancelled=False
    ) is False
    assert should_dispatch_commentary_continuation(
        continue_chunk, continuations_sent=0, has_tool_calls=False, cancelled=True
    ) is False

    # 4. Stream collaborator with cancel_event set during stream does not dispatch continuation
    cancel_ev = threading.Event()
    writes: list[bytes] = []

    def _factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
        cancel_ev.set()
        yield continue_chunk

    out = list(stream_with_commentary_continuation(
        driver_veto,
        object(),
        "p",
        {"cancel_event": cancel_ev},
        _factory,
        lambda: None,
        lambda _h, payload, _c: writes.append(payload),
    ))
    assert not writes and len(out) == 1 and out[0].is_terminal is True

    # 4b. Prior tool_calls chunk in stream suppresses continuation on terminal
    tc_writes: list[bytes] = []

    def _tool_factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
        yield DecodedChunk(tool_calls=[{"id": "call-1", "name": "read_file"}])
        yield continue_chunk

    tc_out = list(stream_with_commentary_continuation(
        driver_veto,
        object(),
        "p",
        {},
        _tool_factory,
        lambda: None,
        lambda _h, payload, _c: tc_writes.append(payload),
    ))
    assert not tc_writes and len(tc_out) == 2 and tc_out[-1].is_terminal is True

    # 5. strip_terminal_for_continuation does not mutate caller dicts
    orig_prov = dict(continue_chunk.raw["_bridge_provenance"])
    stripped = strip_terminal_for_continuation(continue_chunk)
    assert stripped.is_terminal is False
    assert stripped.raw["_bridge_provenance"]["commentary_continued"] is True
    assert continue_chunk.is_terminal is True
    assert continue_chunk.raw["_bridge_provenance"] == orig_prov


def test_prepare_codex_v2_turn_refreshes_thread_only_on_enforce_mode_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([])

    # Start initialized in off mode
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "off")
    assert driver.run_handshake(handle, timeout_s=1.0)
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-1"
    assert driver.protocol_state.developer_instructions_enforce is False

    # Same mode (off -> off) reuses thread
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-1"

    # off -> enforce refreshes thread with directive
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-2"
    assert driver.protocol_state.developer_instructions_enforce is True
    thread_starts = [f for f in handle.written_frames if f.get("method") == "thread/start"]
    assert COMMENTARY_NO_STOP_DIRECTIVE in thread_starts[-1]["params"]["developerInstructions"]

    # enforce -> enforce reuses thread
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-2"

    # enforce -> off refreshes thread without directive
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "off")
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-3"
    assert driver.protocol_state.developer_instructions_enforce is False
    thread_starts = [f for f in handle.written_frames if f.get("method") == "thread/start"]
    assert thread_starts[-1]["params"]["developerInstructions"] == SUPPRESSION_DEVELOPER_INSTRUCTIONS

    # off -> enforce -> shadow refreshes thread without directive
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-4"
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "shadow")
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-5"
    assert driver.protocol_state.developer_instructions_enforce is False
    thread_starts = [f for f in handle.written_frames if f.get("method") == "thread/start"]
    assert thread_starts[-1]["params"]["developerInstructions"] == SUPPRESSION_DEVELOPER_INSTRUCTIONS


def test_empty_result_diag_warning_and_resident_runtime_population(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    diag = EmptyResultDiag(
        reasoning_seen=True, blocked_native_tools=2, items_seen=3,
        last_phase="commentary", model="gpt-6.1-sol",
    )
    with pytest.raises(ResidentStreamError) as exc_info:
        check_empty_terminal({"_retry_empty_result_detection_enabled": True}, False, diag=diag)
    assert exc_info.value.code == "empty_result"
    assert (
        "resident_empty_result_diag model=gpt-6.1-sol reasoning=True "
        "blocked_native_tools=2 items=3 last_phase=commentary"
    ) in caplog.text

    # Verify ResidentBridgeRuntime._stream_and_commit_turn populates all diag fields
    caplog.clear()
    pool = SimpleNamespace(
        _config=StdioPoolConfig(),
        release=lambda *a, **kw: True,
        close_if_idle=lambda *a, **kw: None,
    )
    runtime = ResidentBridgeRuntime(pool, driver=SimpleNamespace())  # type: ignore[arg-type]
    fake_chunks = [
        DecodedChunk(reasoning="secret reasoning text should not appear"),
        DecodedChunk(progress=True, raw={"_bridge_provenance": {"blocked_native_tool": True}}),
        DecodedChunk(progress=True, raw={"kind": "suppressed_native_tool_blocked"}),
        DecodedChunk(
            progress=True,
            raw={"_bridge_provenance": {"item_completed": True, "agent_message_phase": "commentary"}},
        ),
        DecodedChunk(is_terminal=True),
    ]
    monkeypatch.setattr(runtime, "_driver_chunks", lambda state, last_ka_ref=None: iter(fake_chunks))
    turn_state = _TurnState(
        envelope=SimpleNamespace(model="gpt-6.1-sol"),  # type: ignore[arg-type]
        options=ResidentTurnOptions(
            argv_builder=lambda: [],
            extra_turn_context={"_retry_empty_result_detection_enabled": True},
        ),
        session_key="s1",
        slot=SimpleNamespace(
            slot_id="slot-1", lease_id="lease-1",
            handle=SimpleNamespace(generation=1, is_alive=lambda: True),
        ),
        plan=SimpleNamespace(next_state=None),
        non_committable=True,
    )
    with pytest.raises(ResidentStreamError) as rt_exc:
        list(runtime._stream_and_commit_turn(turn_state))
    assert rt_exc.value.code == "empty_result"
    assert (
        "resident_empty_result_diag model=gpt-6.1-sol reasoning=True "
        "blocked_native_tools=2 items=1 last_phase=commentary"
    ) in caplog.text
    assert "secret reasoning text" not in caplog.text


def test_codex_commentary_continue_loc_budget() -> None:
    mod = Path(__file__).resolve().parents[1] / "core" / "stdio_resident" / "codex_commentary_continue.py"
    assert len(mod.read_text(encoding="utf-8").splitlines()) <= 120
