"""L1/L2: живой резидентный конвейер — invoke-конверты EMULATE и tool-активность движка.

Инцидент 2026-12-22 (bridge.log a9eb86fc):
1) live StreamNormalizer (EMULATE+strict_live) убивал ход на текстовом
   `<invoke>` движка: LiveParserError('unexpected service tag: invoke') -> 502.
2) события tool-фазы движка (claude `input_json_delta`, codex `item/*`)
   не двигали idle-окно -> idle_timeout резал живой долгий ход.

Проверка идёт по живому конвейеру (реальный seam LiveToolStreamBridge и реальный
резидентный цикл `_stream_plain` на виртуальных часах), не по записанному stdout
(урок #371).
"""

from __future__ import annotations

import json
import socket
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_io import TIMEOUT
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.runtime_wire import _stream_plain, build_turn_deadlines
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.stdio_resident.turn_deadlines import TurnTimeoutError
from core.tool_emulation import LiveParserError


def _claude_event_frame(event: dict[str, Any]) -> str:
    return json.dumps({"type": "stream_event", "event": event}, ensure_ascii=False)


class _FakeClockHandle:
    """Живой пайп на виртуальных часах: строки приходят со своим сдвигом времени."""

    def __init__(self, events: list[tuple[float, str, object]]) -> None:
        self._events = list(events)
        self.now = 0.0

    def read_line_outcome(self, timeout_s: float):
        if not self._events:
            self.now += timeout_s
            return TIMEOUT, None
        dt, kind, line = self._events[0]
        if dt >= timeout_s:
            self._events[0] = (dt - timeout_s, kind, line)
            self.now += timeout_s
            return TIMEOUT, None
        self._events.pop(0)
        self.now += dt
        if kind == "STDERR":
            return "LINE", SimpleNamespace(is_stderr=True, line=line)
        return "LINE", SimpleNamespace(is_stderr=False, line=line)


def _forbid_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a, **_kw):
        raise AssertionError("network/subprocess I/O is forbidden in T-ISO tests")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)


def _feed_live_invoke(bridge: LiveToolStreamBridge) -> None:
    """Инструментальный вызов движка текстовым invoke-XML, разбитый на живые чанки."""
    for piece in (
        "Собираю источники по данным.\n",
        '<invoke name="bash">',
        '<parameter name="command">',
        "ls -la /tmp",
        "</parameter>",
        "</invoke>\n",
        "Финальный вывод.",
    ):
        bridge.on_sse_event("content", piece)


def test_live_invoke_xml_normalizes_to_tool_calls_streamed() -> None:
    """Красный тест №1: EMULATE+strict_live парсит invoke-XML в tool_calls, не убивая ход."""
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=lambda _kind, _val: True)
    _feed_live_invoke(bridge)
    result = bridge.finalize(raw_text="")
    assert [call.function.name for call in result.tool_calls] == ["bash"]
    assert json.loads(result.tool_calls[0].function.arguments) == {"command": "ls -la /tmp"}


def test_live_invoke_killswitch_keeps_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill-switch BRIDGE_LIVE_INVOKE_NORMALIZATION_ENABLED=0 сохраняет fail-closed отказ."""
    monkeypatch.setenv("BRIDGE_LIVE_INVOKE_NORMALIZATION_ENABLED", "0")
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=lambda _kind, _val: True)
    with pytest.raises(LiveParserError, match="unexpected service tag: invoke"):
        _feed_live_invoke(bridge)


def test_off_and_forbid_modes_still_reject_invoke_envelope() -> None:
    """OFF/FORBID+ERROR не меняются: конверт tool-вызова вне EMULATE остаётся отказом."""
    from core.tool_emulation import StreamNormalizer
    from core.tool_mode import NormalizerModeSpec, ToolMode, ToollessTagPolicy

    for mode in (ToolMode.OFF, ToolMode.FORBID):
        norm = StreamNormalizer.for_mode(NormalizerModeSpec(mode, ToollessTagPolicy.ERROR), strict_live=True)
        with pytest.raises(LiveParserError, match="unexpected service tag: invoke"):
            norm.feed_text('<invoke name="bash"><parameter name="command">ls</parameter></invoke>')
            norm.finish()


def test_claude_input_json_delta_flags_tool_activity() -> None:
    """Красный тест №2a: claude `input_json_delta` (tool-фаза) — полезная активность."""
    driver = ClaudeStreamJsonDriver()
    line = _claude_event_frame(
        {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"comm'}}
    )
    chunk = driver.decode_line(line)
    assert chunk is not None
    assert chunk.tool_activity is True


def test_codex_item_notification_flags_tool_activity() -> None:
    """Красный тест №2b: codex app-server `item/*` уведомления — полезная активность."""
    payload = {"jsonrpc": "2.0", "method": "item/started", "params": {"item": {"type": "command_execution"}}}
    chunk = codex_v2_effects_to_chunk((), payload)
    assert chunk is not None
    assert chunk.tool_activity is True
    driver = CodexAppServerV2Driver()
    driver_chunk = driver.decode_line(json.dumps(payload))
    assert driver_chunk is not None
    assert driver_chunk.tool_activity is True


def test_resident_tool_phase_moves_idle_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Красный тест №3: tool-фаза движка длиннее idle двигает окно; ход живёт до конца.

    Виртуальные часы: текст t=1 (first_progress), tool_use t=31 (tool_calls),
    затем три input_json_delta каждые 55 c (> idle=60 нет, окно должно двигаться),
    терминал t=206. Без движения окна от tool-фазы ход умирает idle_timeout на t=91.
    """
    _forbid_io(monkeypatch)
    dl = build_turn_deadlines(
        StdioPoolConfig(),
        {"turn_idle_timeout_s": 60.0, "first_progress_timeout_s": 30.0, "safety_cap_s": 300.0},
        now=0.0,
        environ={},
    )
    driver = ClaudeStreamJsonDriver()
    events: list[tuple[float, str, object]] = [
        (1.0, "LINE", _claude_event_frame({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "работаю"}})),
        (30.0, "LINE", _claude_event_frame(
            {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}}
        )),
        (55.0, "LINE", _claude_event_frame(
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"comm'}}
        )),
        (55.0, "LINE", _claude_event_frame(
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": 'and": "ls'}}
        )),
        (55.0, "LINE", _claude_event_frame(
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '}'}}
        )),
        (10.0, "LINE", json.dumps({"type": "result", "result": "готово"}, ensure_ascii=False)),
    ]
    handle = _FakeClockHandle(events)
    chunks = list(_stream_plain(driver, handle, {}, dl, now_fn=lambda: handle.now))
    assert chunks and chunks[-1].is_terminal is True


def test_resident_tool_activity_killswitch_restores_idle_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill-switch BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED=0 возвращает прежний idle-обрыв."""
    _forbid_io(monkeypatch)
    monkeypatch.setenv("BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED", "0")
    dl = build_turn_deadlines(
        StdioPoolConfig(),
        {"turn_idle_timeout_s": 60.0, "first_progress_timeout_s": 30.0, "safety_cap_s": 300.0},
        now=0.0,
        environ={},
    )
    driver = ClaudeStreamJsonDriver()
    events: list[tuple[float, str, object]] = [
        (1.0, "LINE", _claude_event_frame({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "работаю"}})),
        (30.0, "LINE", _claude_event_frame(
            {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}}
        )),
        (55.0, "LINE", _claude_event_frame(
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"comm'}}
        )),
        (55.0, "LINE", _claude_event_frame(
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": 'and": "ls'}}
        )),
    ]
    handle = _FakeClockHandle(events)
    with pytest.raises(TurnTimeoutError) as exc_info:
        list(_stream_plain(driver, handle, {}, dl, now_fn=lambda: handle.now))
    assert exc_info.value.timeout_kind == "idle"


def test_decoded_chunk_tool_activity_defaults_off() -> None:
    """Контракт поля: по умолчанию активность не заявлена (fail-closed по умолчанию)."""
    chunk = DecodedChunk()
    assert chunk.tool_activity is False
