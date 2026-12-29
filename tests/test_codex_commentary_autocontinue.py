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
from core.exec_profile_types import ExecPlan
from core.request_retry_resident import EmptyResultDiag, EmptyResultDiagAccumulator, check_empty_terminal
import core.stdio_resident.runtime_wire as runtime_wire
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


def _continue_once_chunk(*, is_tool_stop: bool = False) -> DecodedChunk:
    return DecodedChunk(
        is_terminal=True,
        is_tool_stop=is_tool_stop,
        raw={"_bridge_provenance": {"commentary_decision": {"action": "continue_once", "should_continue": True}}},
    )


def test_prepare_codex_v2_turn_server_exec_and_override_no_prompt_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = CodexAppServerV2Driver()
    handle = _ScriptedCodexHandle([])
    assert driver.run_handshake(handle, timeout_s=1.0)

    # 1. Explicit developer_instructions override without directive does not trigger refresh loop
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": True}, 1.0)
    assert driver.protocol_state.thread_id == "thread-1"
    assert driver.protocol_state.developer_instructions_enforce is True
    assert prepare_codex_v2_turn(
        driver, handle,
        {"suppress_builtin_tools": True, "developer_instructions": "custom override without directive"},
        1.0,
    )
    assert driver.protocol_state.thread_id == "thread-1"
    assert len([f for f in handle.written_frames if f.get("method") == "thread/start"]) == 1

    # 2. Server ExecPlan + suppress_builtin_tools=True + mode=enforce omits developerInstructions
    # and keeps developer_instructions_enforce=False (note: line 122 intentionally creates a fresh
    # thread per server-exec turn per ad7bbfde isolation contract).
    server_plan = ExecPlan(
        requested_profile="ro",
        effective_profile="ro",
        execution_mode="server",
        canonical_cwd="/private/work",
        capabilities=None,
        authorization_scope="scope",
        grant_id="grant",
        config_generation=1,
        requires_cwd_lock=False,
    )
    assert prepare_codex_v2_turn(
        driver, handle, {"exec_plan": server_plan, "suppress_builtin_tools": True}, 1.0
    )
    assert driver.protocol_state.suppress_tools is False
    assert driver.protocol_state.developer_instructions_enforce is False
    server_starts = [f for f in handle.written_frames if f.get("method") == "thread/start"]
    assert "developerInstructions" not in server_starts[-1]["params"]


def test_final_gate_mode_flip_and_cancel_suppress_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for scenario in ("mode_flip_off", "mode_flip_shadow", "cancel_on_close", "cancel_non_terminal"):
        monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
        cancel_ev = threading.Event()
        encodes: list[tuple[str, dict[str, Any]]] = []
        writes: list[bytes] = []
        pending = _continue_once_chunk()

        class _SpyEncoder:
            def encode_turn(self, prompt: str, turn_context: dict[str, Any] | None = None) -> bytes:
                encodes.append((prompt, dict(turn_context or {})))
                return b"{}"

        def _make_factory(sc: str, ev: threading.Event) -> Callable[[dict[str, Any]], Iterator[DecodedChunk]]:
            def _factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
                try:
                    if sc == "cancel_non_terminal":
                        yield DecodedChunk(text="progress")
                        ev.set()
                    yield pending
                finally:
                    if sc == "mode_flip_off":
                        monkeypatch.setenv(COMMENTARY_POLICY_ENV, "off")
                    elif sc == "mode_flip_shadow":
                        monkeypatch.setenv(COMMENTARY_POLICY_ENV, "shadow")
                    elif sc == "cancel_on_close":
                        ev.set()
            return _factory

        out = list(stream_with_commentary_continuation(
            _SpyEncoder(), object(), "p", {"cancel_event": cancel_ev},
            _make_factory(scenario, cancel_ev), lambda: None,
            lambda _h, payload, _c: writes.append(payload),
        ))
        assert not encodes, f"{scenario}: unexpected encode_turn"
        assert not writes, f"{scenario}: unexpected write_fn"
        assert out[-1] is pending and out[-1].is_terminal is True


def test_continuation_ctx_strips_images(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    seen_ctxs: list[dict[str, Any]] = []
    sent_turns = 0

    class _SpyEncoder:
        def encode_turn(self, prompt: str, turn_context: dict[str, Any] | None = None) -> bytes:
            assert prompt == COMMENTARY_CONTINUE_PROMPT
            seen_ctxs.append(dict(turn_context or {}))
            return b"{}"

    def _factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
        nonlocal sent_turns
        sent_turns += 1
        if sent_turns == 1:
            yield _continue_once_chunk()
        else:
            yield DecodedChunk(text=_FINAL_TEXT, is_terminal=True)

    orig_ctx: dict[str, Any] = {
        "images": [{"url": "data:image/png;base64,AAAA"}],
        "suppress_builtin_tools": True,
    }
    out = list(stream_with_commentary_continuation(
        _SpyEncoder(), object(), "p", orig_ctx, _factory,
        lambda: None, lambda _h, _p, _c: None,
    ))
    assert len(seen_ctxs) == 1
    assert "images" not in seen_ctxs[0]
    assert seen_ctxs[0]["_commentary_continuation"] is True
    assert "images" in orig_ctx
    assert out[0].is_terminal is False and out[-1].is_terminal is True


def test_non_terminal_error_tool_stop_and_prior_stream_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")

    # 1. Non-terminal chunk.error suppresses continuation
    err_encodes: list[str] = []
    err_writes: list[bytes] = []

    class _SpyEncoder:
        def __init__(self, sink: list[str], events: list[str] | None = None) -> None:
            self._sink = sink
            self._events = events

        def encode_turn(self, prompt: str, turn_context: dict[str, Any] | None = None) -> bytes:
            _ = turn_context
            if self._events is not None:
                self._events.append("encode")
            self._sink.append(prompt)
            return b"{}"

    def _err_factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
        yield DecodedChunk(error="transient upstream error")
        yield _continue_once_chunk()

    err_out = list(stream_with_commentary_continuation(
        _SpyEncoder(err_encodes), object(), "p", {}, _err_factory,
        lambda: None, lambda _h, payload, _c: err_writes.append(payload),
    ))
    assert not err_encodes and not err_writes and err_out[-1].is_terminal is True

    # 2. Terminal is_tool_stop=True suppresses continuation
    ts_encodes: list[str] = []
    ts_writes: list[bytes] = []
    ts_out = list(stream_with_commentary_continuation(
        _SpyEncoder(ts_encodes), object(), "p", {},
        lambda _ctx: iter([_continue_once_chunk(is_tool_stop=True)]),
        lambda: None, lambda _h, payload, _c: ts_writes.append(payload),
    ))
    assert not ts_encodes and not ts_writes and ts_out[-1].is_terminal is True

    # 3. Prior stream generator .close() runs before encode_turn and write_fn
    events: list[str] = []
    close_encodes: list[str] = []
    round_idx = 0

    def _close_factory(_ctx: dict[str, Any]) -> Iterator[DecodedChunk]:
        nonlocal round_idx
        round_idx += 1
        try:
            if round_idx == 1:
                yield _continue_once_chunk()
            else:
                yield DecodedChunk(text="done", is_terminal=True)
        finally:
            events.append(f"close-{round_idx}")

    list(stream_with_commentary_continuation(
        _SpyEncoder(close_encodes, events), object(), "p", {}, _close_factory,
        lambda: events.append("dispatched"),
        lambda _h, _p, _c: events.append("write"),
    ))
    assert events == ["close-1", "encode", "write", "dispatched", "close-2"]


def test_empty_result_diag_sanitizes_model_and_phase_and_raw_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    diag = EmptyResultDiag(model="bad\r\nmodel!", last_phase="evil\nINJECT")
    with pytest.raises(ResidentStreamError) as exc_info:
        check_empty_terminal({"_retry_empty_result_detection_enabled": True}, False, diag=diag)
    assert exc_info.value.code == "empty_result"
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "model=bad__model_" in msg
    assert "last_phase=unknown" in msg
    assert "\r" not in msg and "\n" not in msg and "INJECT" not in msg

    # Raw method="item/completed" fallback without _bridge_provenance
    acc = EmptyResultDiagAccumulator(model="bad\rmodel!")
    acc.observe(DecodedChunk(raw={
        "method": "item/completed",
        "params": {"item": {"type": "agentMessage", "phase": "commentary"}},
    }))
    snap = acc.snapshot()
    assert snap.model == "bad_model_"
    assert snap.items_seen == 1
    assert snap.last_phase == "commentary"

    # Unknown phase normalizes to "unknown"; None stays None
    acc_none = EmptyResultDiagAccumulator(model="gpt-6.1-sol")
    assert acc_none.snapshot().last_phase is None
    acc_none.observe(DecodedChunk(raw={"_bridge_provenance": {"agent_message_phase": "bogus\nphase"}}))
    assert acc_none.snapshot().last_phase == "unknown"


def test_runtime_wire_skips_commentary_continuation_for_non_codex_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    called = False

    def _fail_if_called(*_a: Any, **_kw: Any) -> Iterator[DecodedChunk]:
        nonlocal called
        called = True
        return iter(())

    monkeypatch.setattr(runtime_wire, "stream_with_commentary_continuation", _fail_if_called)

    class _NonCodexDriver:
        capabilities = SimpleNamespace(protocol_name="claude-stream-json")

        def run_handshake(self, handle: Any, timeout_s: float = 1.0) -> bool:
            _ = (handle, timeout_s)
            return True

        def prepare_turn(self, handle: Any, ctx: dict[str, Any], timeout_s: float = 1.0) -> bool:
            _ = (handle, ctx, timeout_s)
            return True

        def encode_turn(self, prompt: str, ctx: dict[str, Any] | None = None) -> bytes:
            _ = (prompt, ctx)
            return b'{"type":"user"}\n'

        def decode_line(self, raw_line: str) -> DecodedChunk:
            _ = raw_line
            return _continue_once_chunk()

        def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
            _ = (raw_line, decoded)
            return True

    class _OneLineHandle:
        generation = 1
        written: list[bytes] = []

        def is_alive(self) -> bool:
            return True

        def write(self, data: bytes) -> None:
            self.written.append(data)

        def read_line_outcome(self, timeout_s: float = 1.0) -> tuple[str, SimpleNamespace]:
            _ = timeout_s
            return "LINE", SimpleNamespace(is_stderr=False, line="{}\n")

    dispatched = 0

    def _on_dispatched() -> None:
        nonlocal dispatched
        dispatched += 1

    chunks = list(stream_driver_turn(
        _NonCodexDriver(), _OneLineHandle(), SimpleNamespace(tools=[]),
        {"prompt": "hi", "timeouts": (1.0, 1.0)}, _on_dispatched,
    ))
    assert called is False
    assert dispatched == 1
    assert len(chunks) == 1 and chunks[0].is_terminal is True
