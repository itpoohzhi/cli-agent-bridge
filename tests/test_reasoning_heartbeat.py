"""L1-регрессии инцидента req_1b4dea97c6091a1f (вторая часть): активность хода и heartbeat.

Инцидент: Codex app-server (0.177.4) не стримит reasoning-дельты вовсе — reasoning-сводка
приходит только в `item/completed`; клиент Vibe игнорирует SSE-комментарии `: keepalive`
и рвёт стрим по таймауту молчания (720 с / 300 с). Требуем:
1) живые фреймы хода без клиентской дельты продлевают окно активности и снимают
   `first_progress` (иначе мост сам обрывает живой ход по 840/600 с);
2) reasoning-сводка из `item/completed` доходит до `delta.reasoning_content`;
3) молчащий, но живой ход получает настоящую delta.reasoning_content (heartbeat)
   по kill-switch-флагу (дефолт — выключено).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import replace
from email.message import Message
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.stdio_resident.protocol_driver as protocol_driver  # noqa: E402
from adapters.stdio_resident_delta import stream_assembled_deltas  # noqa: E402
from core import sse_reasoning_heartbeat as hb  # noqa: E402
from core.stdio_resident import codex_protocol_fsm as fsm  # noqa: E402
from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate  # noqa: E402
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk  # noqa: E402
from core.stdio_resident.activity_kinds import useful_activity_kind as _useful_activity_kind  # noqa: E402
from core.stdio_resident.turn_deadlines import _TurnDeadlines  # noqa: E402
from core.stdio_resident.turn_stream import TurnStreamAssembler  # noqa: E402
from core.timeout_ladder import ActivityKind  # noqa: E402

SOL = "gpt-6.1-sol"
EV, PH, EF = fsm.EventKind, fsm.ProtocolPhase, fsm.EffectKind


def _boot_turn() -> fsm.ProtocolState:
    s, _ = fsm.transition(fsm.ProtocolState(), fsm.ProtocolEvent(EV.START_INITIALIZE))
    s, _ = fsm.transition(
        s,
        fsm.ProtocolEvent(
            EV.SERVER_FRAME, {"id": 1, "result": {"userAgent": "codex/0.177.4"}}
        ),
    )
    s, _ = fsm.transition(
        s, fsm.ProtocolEvent(EV.START_THREAD, {"model": SOL, "ephemeral": True})
    )
    s, _ = fsm.transition(
        s,
        fsm.ProtocolEvent(
            EV.SERVER_FRAME,
            {"id": s.pending_request_id, "result": {"thread": {"id": "thr-1"}}},
        ),
    )
    s, _ = fsm.transition(
        s,
        fsm.ProtocolEvent(
            EV.START_TURN,
            {"prompt": "PING", "model": SOL, "effort": "high", "summary": "auto"},
        ),
    )
    s, _ = fsm.transition(
        s,
        fsm.ProtocolEvent(
            EV.SERVER_FRAME,
            {"id": s.pending_request_id, "result": {"turn": {"id": "t1"}}},
        ),
    )
    assert s.phase is PH.TURN_ACTIVE and s.turn_id == "t1"
    return s


def _frame(
    s: fsm.ProtocolState, method: str, params: dict[str, object]
) -> fsm.TransitionResult:
    return fsm.transition(
        s, fsm.ProtocolEvent(EV.SERVER_FRAME, {"method": method, "params": params})
    )


def test_reasoning_item_started_emits_progress_only() -> None:
    s, effects = _frame(
        _boot_turn(),
        "item/started",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "id": "rs-1", "summary": [], "content": []},
        },
    )
    assert [e.kind for e in effects] == [EF.EMIT_PROGRESS]
    chunk = codex_v2_effects_to_chunk(effects, {"method": "item/started", "params": {}})
    assert (
        chunk is not None
        and chunk.progress is True
        and not chunk.reasoning
        and not chunk.text
    )
    assert _useful_activity_kind(chunk, False) is ActivityKind.REASONING


def test_reasoning_item_completed_delivers_summary_as_reasoning() -> None:
    s, effects = _frame(
        _boot_turn(),
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {
                "type": "reasoning",
                "id": "rs-1",
                "summary": ["**Проверяю**", "считаю"],
                "content": [],
            },
        },
    )
    kinds = [e.kind for e in effects]
    assert EF.EMIT_DELTA in kinds and EF.EMIT_PROGRESS in kinds
    chunk = codex_v2_effects_to_chunk(
        effects, {"method": "item/completed", "params": {}}
    )
    assert chunk is not None and chunk.reasoning == "**Проверяю**\n\nсчитаю"
    assert chunk.progress is True
    delta = TurnStreamAssembler(usage_enabled=False).process_chunk(chunk)
    assert delta.reasoning_content == "**Проверяю**\n\nсчитаю"


@pytest.mark.parametrize("turn_params", [{}, {"turnId": None}, {"turnId": "OTHER"}, {"turnId": "t1"}])
def test_item_completed_summary_requires_matching_turn_id(
    turn_params: dict[str, object],
) -> None:
    s = _boot_turn()
    params: dict[str, object] = {
        "threadId": "thr-1",
        "item": {"type": "reasoning", "id": "rs-1", "summary": ["Итог"]},
        **turn_params,
    }
    next_state, effects = _frame(s, "item/completed", params)
    assert next_state == s
    if turn_params.get("turnId") == "OTHER":
        assert effects == ()
    elif turn_params.get("turnId") == "t1":
        assert [e.kind for e in effects] == [EF.EMIT_DELTA, EF.EMIT_PROGRESS]
        assert effects[0].payload["delta"] == "Итог"
    else:
        assert [e.kind for e in effects] == [EF.EMIT_PROGRESS]
    _, thread_effects = _frame(s, "thread/status/changed", {"threadId": "thr-1"})
    assert [e.kind for e in thread_effects] == [EF.EMIT_PROGRESS]


def test_summary_streamed_by_deltas_is_not_duplicated_at_item_completed() -> None:
    """F-001/F-008 (Совет r1): сводка, отданная summaryTextDelta, не дублируется."""
    s0 = _boot_turn()
    s1, e1 = _frame(
        s0,
        "item/reasoning/summaryTextDelta",
        {"threadId": "thr-1", "turnId": "t1", "itemId": "rs-1", "delta": "**Думаю**"},
    )
    assert [e.kind for e in e1] == [EF.EMIT_DELTA]
    s2, e2 = _frame(
        s1,
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "id": "rs-1", "summary": ["**Думаю**"], "content": []},
        },
    )
    assert [e.kind for e in e2] == [EF.EMIT_PROGRESS]
    chunk = codex_v2_effects_to_chunk(e2, {"method": "item/completed", "params": {}})
    assert chunk is not None and chunk.progress is True and not chunk.reasoning
    # item без streamed-дельт по-прежнему отдаёт сводку на item/completed.
    _s3, e3 = _frame(
        s2,
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "id": "rs-2", "summary": ["Свежая"], "content": []},
        },
    )
    assert [e.kind for e in e3] == [EF.EMIT_DELTA, EF.EMIT_PROGRESS]


def test_empty_summary_delta_does_not_suppress_item_completed() -> None:
    """F-019: пустая или пробельная summaryTextDelta не подавляет item/completed."""
    s0 = _boot_turn()
    s1, e1 = _frame(
        s0,
        "item/reasoning/summaryTextDelta",
        {"threadId": "thr-1", "turnId": "t1", "itemId": "rs-1", "delta": ""},
    )
    assert [e.kind for e in e1] == [EF.EMIT_DELTA]
    assert "rs-1" not in s1.streamed_summary_items
    s2, e2 = _frame(
        s1,
        "item/reasoning/summaryTextDelta",
        {"threadId": "thr-1", "turnId": "t1", "itemId": "rs-1", "delta": "  \n\t "},
    )
    assert [e.kind for e in e2] == [EF.EMIT_DELTA]
    assert "rs-1" not in s2.streamed_summary_items
    _s3, e3 = _frame(
        s2,
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "id": "rs-1", "summary": ["Финальная сводка"], "content": []},
        },
    )
    assert [e.kind for e in e3] == [EF.EMIT_DELTA, EF.EMIT_PROGRESS]
    assert e3[0].payload["delta"] == "Финальная сводка"


def test_streamed_summary_items_reset_between_turns() -> None:
    """F-001/F-023: streamed_summary_items сбрасывается на всех границах хода."""
    s0 = _boot_turn()
    s1, _ = _frame(
        s0,
        "item/reasoning/summaryTextDelta",
        {"threadId": "thr-1", "turnId": "t1", "itemId": "rs-1", "delta": "Ход 1"},
    )
    assert s1.streamed_summary_items == ("rs-1",)
    s_done, _ = _frame(
        s1, "turn/completed", {"threadId": "thr-1", "turn": {"id": "t1", "status": "completed"}}
    )
    assert s_done.streamed_summary_items == ()
    s_t2, _ = fsm.transition(
        replace(s_done, streamed_summary_items=("stale-id",)),
        fsm.ProtocolEvent(EV.START_TURN, {"prompt": "NEXT", "model": SOL, "summary": "auto"}),
    )
    assert s_t2.streamed_summary_items == ()
    s_t2, _ = fsm.transition(
        s_t2,
        fsm.ProtocolEvent(EV.SERVER_FRAME, {"id": s_t2.pending_request_id, "result": {"turn": {"id": "t2"}}}),
    )
    _s_t2_done, e_t2 = _frame(
        s_t2,
        "item/completed",
        {"threadId": "thr-1", "turnId": "t2", "item": {"type": "reasoning", "id": "rs-1", "summary": ["Ход 2"], "content": []}},
    )
    assert [e.kind for e in e_t2] == [EF.EMIT_DELTA, EF.EMIT_PROGRESS]
    s_adv, _ = fsm.transition(s1, fsm.ProtocolEvent(EV.ADVANCE_EPOCH))
    assert s_adv.streamed_summary_items == ()
    s_fail, _ = fsm.transition(
        s1, fsm.ProtocolEvent(EV.TRANSPORT_ERROR, {"code": "err", "message": "boom"})
    )
    assert s_fail.streamed_summary_items == ()


def test_null_item_id_never_becomes_none_string() -> None:
    """F-002: itemId/item.id == None нормализуется в '', а не в 'None'."""
    s0 = _boot_turn()
    s1, e1 = _frame(
        s0,
        "item/reasoning/summaryTextDelta",
        {"threadId": "thr-1", "turnId": "t1", "itemId": None, "delta": "Мысль"},
    )
    assert [e.kind for e in e1] == [EF.EMIT_DELTA]
    assert e1[0].payload["item_id"] == ""
    assert s1.streamed_summary_items == ()
    _s2, e2 = _frame(
        s1,
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "id": None, "summary": ["Итоговая мысль"], "content": []},
        },
    )
    assert [e.kind for e in e2] == [EF.EMIT_DELTA, EF.EMIT_PROGRESS]
    assert e2[0].payload["item_id"] == ""
    assert e2[0].payload["delta"] == "Итоговая мысль"


def test_activity_frame_from_foreign_turn_is_ignored() -> None:
    _s, effects = _frame(
        _boot_turn(),
        "item/started",
        {"threadId": "thr-1", "turnId": "OTHER", "item": {"type": "reasoning"}},
    )
    assert effects == ()


@pytest.mark.parametrize(
    "method",
    [
        "thread/tokenUsage/updated",
        "thread/status/changed",
        "hook/started",
        "mcpServer/startupStatus/updated",
    ],
)
def test_auxiliary_activity_frames_slide_window(method: str) -> None:
    _s, effects = _frame(_boot_turn(), method, {"threadId": "thr-1"})
    assert [e.kind for e in effects] == [EF.EMIT_PROGRESS]


def test_decoded_chunk_positional_tool_activity_preserved() -> None:
    chunk = protocol_driver.DecodedChunk(
        "", "", [], False, False, {}, None, None, None, True
    )
    assert chunk.tool_activity is True
    assert chunk.progress is False


def test_progress_chunk_does_not_emit_empty_sse_frames() -> None:
    progress_chunk = protocol_driver.DecodedChunk(
        progress=True, raw={"method": "item/started"}
    )
    frames = list(stream_assembled_deltas((progress_chunk,), usage_enabled=False))
    assert frames == []


def test_progress_chunk_keeps_real_deltas_streaming() -> None:
    s, effects = _frame(
        _boot_turn(),
        "item/completed",
        {
            "threadId": "thr-1",
            "turnId": "t1",
            "item": {"type": "reasoning", "summary": ["думаю"]},
        },
    )
    chunk = codex_v2_effects_to_chunk(
        effects, {"method": "item/completed", "params": {}}
    )
    assert chunk is not None
    frames = list(stream_assembled_deltas((chunk,), usage_enabled=False))
    assert len(frames) == 1
    assert frames[0]["choices"][0]["delta"]["reasoning_content"] == "думаю"


def test_lifecycle_progress_removes_first_progress_and_slides_idle() -> None:
    now = 1000.0
    dl = _TurnDeadlines(
        idle_s=600.0,
        safety_deadline=now + 3600.0,
        first_progress_deadline=now + 840.0,
        idle_deadline=now + 600.0,
    )
    progress_chunk = protocol_driver.DecodedChunk(progress=True)
    kind = _useful_activity_kind(progress_chunk, False)
    assert kind is ActivityKind.REASONING
    dl.record_useful(now + 3.9, kind)
    assert dl.has_progress, "item/started снимает требование first_progress"
    assert dl.idle_deadline > now + 600.0, "окно активности продлено живым фреймом хода"
    # Живой фрейм каждые ~5 минут держит ход: 20 минут размышлений не рвутся.
    for offset in (300.0, 600.0, 900.0, 1200.0):
        dl.record_useful(now + offset, kind)
        assert dl.next_timeout(now + offset) > 0.0


def test_heartbeat_flag_defaults_off_and_is_kill_switched(tmp_path: Path) -> None:
    # F-007 (Совет r1): герметичность — явный путь конфига, живой dynamic_config.json не читается.
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "none.json")}
    assert hb.heartbeat_enabled(env) is False
    assert hb.heartbeat_enabled({**env, hb.HEARTBEAT_ENABLED_FLAG: "true"}) is True
    assert hb.heartbeat_enabled({**env, hb.HEARTBEAT_ENABLED_FLAG: "0"}) is False


def test_heartbeat_interval_clamped_below_vibe_idle_window(tmp_path: Path) -> None:
    cfg = tmp_path / "none.json"
    assert hb.heartbeat_interval_s({}, config_path=cfg) == hb.DEFAULT_INTERVAL_S < 300.0
    assert hb.MAX_INTERVAL_S < 300.0, "F-015: верх клампа строго меньше idle-окна Vibe"
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "1"}, config_path=cfg)
        == hb.MIN_INTERVAL_S
    )
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "9999"}, config_path=cfg)
        == hb.MAX_INTERVAL_S
    )
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "bad"}, config_path=cfg)
        == hb.DEFAULT_INTERVAL_S
    )


def test_heartbeat_text_is_never_empty(tmp_path: Path) -> None:
    cfg = tmp_path / "none.json"
    assert hb.heartbeat_text({}, config_path=cfg) == hb.DEFAULT_TEXT
    assert (
        hb.heartbeat_text({hb.HEARTBEAT_TEXT_ENV: "  "}, config_path=cfg)
        == hb.DEFAULT_TEXT
    )
    assert (
        hb.heartbeat_text({hb.HEARTBEAT_TEXT_ENV: "thinking"}, config_path=cfg)
        == "thinking"
    )


def test_heartbeat_text_collapses_newlines_to_single_line(tmp_path: Path) -> None:
    """F-004/F-006: heartbeat_text схлопывает переводы строк и пробелы в одну строку."""
    cfg = tmp_path / "none.json"
    assert (
        hb.heartbeat_text(
            {hb.HEARTBEAT_TEXT_ENV: "  still\nthinking\r\n\tnow  "}, config_path=cfg
        )
        == "still thinking now"
    )
    assert (
        hb.heartbeat_text({hb.HEARTBEAT_TEXT_ENV: "\n\r\t   "}, config_path=cfg)
        == hb.DEFAULT_TEXT
    )


def test_missing_dynamic_config_falls_back_to_defaults(tmp_path: Path) -> None:
    """Чистое окружение (CI): dynamic_config.json отсутствует -> дефолты, без AttributeError."""
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "none.json")}
    assert hb.heartbeat_interval_s(env) == hb.DEFAULT_INTERVAL_S
    assert hb.heartbeat_text(env) == hb.DEFAULT_TEXT
    assert hb.heartbeat_enabled(env) is False


class _GateFakeHandler:
    """Минимальный handler для проверки pre-header-live флеша heartbeat-гейта."""

    def __init__(self) -> None:
        self.responses: list[int] = []
        self.headers_list: list[tuple[str, str]] = []
        self._response_status: int | None = None
        self._headers_already_sent = False
        self._client_write_dead = False
        self.close_connection = False

    def send_response(self, status: int, message: str | None = None) -> None:
        self.responses.append(status)

    def send_header(self, key: str, value: str) -> None:
        self.headers_list.append((key, value))

    def end_headers(self) -> None:
        return None


def _heartbeat_gate(
    handler: _GateFakeHandler, *, defer_zc: bool, child_alive: bool = True
) -> ZeroCanonSseHeaderGate:

    gate = ZeroCanonSseHeaderGate(
        handler=handler,
        ctx={},
        managed_turn=None,
        trace_headers=(),
        pruned=("", None),
        defer_zc_headers=defer_zc,
        defer_routed_headers=True,
    )
    gate.mark_post_dispatch_live(lambda: child_alive)
    return gate


def test_heartbeat_flag_off_never_flushes_deferred_headers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Без флага heartbeat pre-header-live флеш запрещён: 0 байт клиенту."""
    monkeypatch.delenv(hb.HEARTBEAT_ENABLED_FLAG, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.delenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _GateFakeHandler()
    gate = _heartbeat_gate(handler, defer_zc=False)
    assert gate.allow_keepalive(heartbeat=True) is False
    assert handler.responses == []
    assert handler._headers_already_sent is False


def test_heartbeat_flag_on_flushes_headers_for_live_child(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Флаг heartbeat разрешает ранний 200 + X-Bridge-Keepalive-Mode при живом ребёнке."""
    monkeypatch.setenv(hb.HEARTBEAT_ENABLED_FLAG, "true")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.delenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    handler = _GateFakeHandler()
    gate = _heartbeat_gate(handler, defer_zc=False)
    assert gate.allow_keepalive() is False
    assert handler.responses == []
    assert gate.allow_keepalive(heartbeat=True) is True
    assert handler.responses == [200]
    assert handler._headers_already_sent is True
    assert ("X-Bridge-Keepalive-Mode", "pre-header-live") in handler.headers_list


def test_heartbeat_never_bypasses_zero_canon_or_dead_child(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Zero-Canon и мёртвый ребёнок остаются fail-closed даже при включённом heartbeat."""
    monkeypatch.setenv(hb.HEARTBEAT_ENABLED_FLAG, "true")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.delenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    zc_handler = _GateFakeHandler()
    zc_gate = _heartbeat_gate(zc_handler, defer_zc=True)
    assert zc_gate.allow_keepalive(heartbeat=True) is False
    assert zc_handler.responses == []
    dead_handler = _GateFakeHandler()
    dead_gate = _heartbeat_gate(dead_handler, defer_zc=False, child_alive=False)
    assert dead_gate.allow_keepalive(heartbeat=True) is False
    assert dead_handler.responses == []


def _parse_sse_delta(frame: str) -> dict[str, object]:
    assert frame.startswith("data: ") and frame.endswith("\n\n")
    payload = json.loads(frame.removeprefix("data: ").strip())
    return payload["choices"][0]["delta"]


class _FakeConn:
    def __init__(self, timeout: float = 300.0) -> None:
        self.timeout: float | None = timeout

    def gettimeout(self) -> float | None:
        return self.timeout

    def settimeout(self, value: float | None) -> None:
        self.timeout = value


class _FakeLease:
    def record_discard(self, _reason: str) -> None:
        return None

    def release(self) -> None:
        return None


class _ProbeDone(BaseException):
    pass


class _ServeSseFakeHandler(_GateFakeHandler):
    def __init__(
        self,
        on_dispatch: Callable[
            [dict[str, object], Callable[[], bool], Callable[[str, str], bool]], None
        ],
    ) -> None:
        super().__init__()
        self.emitted: list[str] = []
        self.connection = _FakeConn()
        self.headers = Message()
        self.path = "/v1/chat/completions"
        self._trace: object = None
        self._context_pruned: object = None
        self._active_managed_turn: object = None
        self._turn_mode: object = None
        self._on_dispatch = on_dispatch
        self.probed = False

    def _current_lease(self) -> _FakeLease:
        return _FakeLease()

    def _emit(self, frame: str) -> bool:
        self.emitted.append(frame)
        return True

    def _telemetry_note(self, **_kwargs: object) -> None:
        return None

    def _telemetry_gone(self) -> None:
        return None

    def _dispatch(
        self,
        ctx: dict[str, object],
        keepalive: Callable[[], bool],
        sse_writer: Callable[[str, str], bool],
    ) -> object:
        self._on_dispatch(ctx, keepalive, sse_writer)
        self.probed = True
        raise _ProbeDone()


def _patch_sse_heartbeat_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: list[float]
) -> tuple[Any, list[Any]]:
    import server
    from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate

    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.delenv(hb.HEARTBEAT_ENABLED_FLAG, raising=False)
    monkeypatch.delenv(hb.HEARTBEAT_INTERVAL_ENV, raising=False)
    monkeypatch.delenv(hb.HEARTBEAT_TEXT_ENV, raising=False)
    monkeypatch.delenv("BRIDGE_STREAM_SSE_REASONING_HEARTBEAT_INTERVAL_S", raising=False)
    monkeypatch.delenv("BRIDGE_STREAM_SSE_REASONING_HEARTBEAT_TEXT", raising=False)
    monkeypatch.delenv("BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", raising=False)
    monkeypatch.setattr(server, "_trace_headers", lambda _t: ())
    orig_for_request: Any = ZeroCanonSseHeaderGate.for_request
    gates: list[Any] = []

    def _capture_gate(*args: Any, **kwargs: Any) -> Any:
        gate = orig_for_request(*args, **kwargs)
        gates.append(gate)
        return gate

    monkeypatch.setattr(ZeroCanonSseHeaderGate, "for_request", staticmethod(_capture_gate))
    return server, gates


def test_serve_sse_heartbeat_does_not_reset_clock_on_failed_emit() -> None:
    import ast
    import inspect
    import textwrap
    from types import SimpleNamespace

    import server

    source = textwrap.dedent(inspect.getsource(server.Handler._serve_sse_body))
    helper = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "emit_reasoning_heartbeat"
    )
    last_live_at = [1000.0]
    emitted: list[object] = []

    def failed_emit(frame: object) -> bool:
        emitted.append(frame)
        return False

    namespace: dict[str, Any] = {
        "gate": SimpleNamespace(ensure_live_headers=lambda: True),
        "_sse_heartbeat": SimpleNamespace(heartbeat_text=lambda: hb.DEFAULT_TEXT),
        "chunk": lambda payload: payload,
        "emit": failed_emit,
        "last_live_at": last_live_at,
        "time": SimpleNamespace(monotonic=lambda: 2000.0),
    }
    module = ast.Module(body=[helper], type_ignores=[])
    exec(compile(module, "<heartbeat-helper>", "exec"), namespace)
    heartbeat = cast(Callable[[], bool], namespace["emit_reasoning_heartbeat"])
    assert heartbeat() is False
    assert emitted == [{"reasoning_content": hb.DEFAULT_TEXT}]
    assert last_live_at == [1000.0]


def test_serve_sse_heartbeat_emits_on_silence_and_resets_on_live_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F-005/F-021: прямой L1-тест keepalive/heartbeat/sse_writer в server._serve_sse_body."""
    clock = [1000.0]
    server, gates = _patch_sse_heartbeat_env(monkeypatch, tmp_path, clock)

    def _probe(
        _ctx: dict[str, object],
        keepalive: Callable[[], bool],
        sse_writer: Callable[[str, str], bool],
    ) -> None:
        if not handler._headers_already_sent:
            gates[-1].mark_post_dispatch_live(lambda: True)
        # 1) Флаг on + тишина >= интервала -> живая delta.reasoning_content.
        monkeypatch.setenv(hb.HEARTBEAT_ENABLED_FLAG, "true")
        clock[0] += hb.DEFAULT_INTERVAL_S + 1.0
        assert keepalive() is True
        assert _parse_sse_delta(handler.emitted[-1]) == {"reasoning_content": hb.DEFAULT_TEXT}
        assert handler.connection.timeout == 300.0
        # 2) Флаг off -> обычный SSE-комментарий `: keepalive`.
        monkeypatch.setenv(hb.HEARTBEAT_ENABLED_FLAG, "false")
        clock[0] += hb.DEFAULT_INTERVAL_S + 1.0
        before = len(handler.emitted)
        assert keepalive() is True
        assert handler.emitted[before:] == [": keepalive\n\n"]
        # 3) Живая запись sse_writer сбрасывает last_live_at: немедленный keepalive не шлёт heartbeat.
        monkeypatch.setenv(hb.HEARTBEAT_ENABLED_FLAG, "true")
        assert sse_writer("content", "привет") is True
        assert _parse_sse_delta(handler.emitted[-1]) == {"content": "привет"}
        clock[0] += 1.0
        before = len(handler.emitted)
        assert keepalive() is True
        assert handler.emitted[before:] == [": keepalive\n\n"]
        # 4) После нового интервала тишины heartbeat снова отправляется.
        clock[0] += hb.DEFAULT_INTERVAL_S
        before = len(handler.emitted)
        assert keepalive() is True
        assert len(handler.emitted) == before + 1
        assert _parse_sse_delta(handler.emitted[-1]) == {"reasoning_content": hb.DEFAULT_TEXT}

    handler = _ServeSseFakeHandler(_probe)
    with pytest.raises(_ProbeDone):
        server.Handler._serve_sse_body(cast(Any, handler), {"model": SOL})
    assert handler.probed is True
