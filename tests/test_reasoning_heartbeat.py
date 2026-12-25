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

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.stdio_resident.protocol_driver as protocol_driver  # noqa: E402
from adapters.stdio_resident_delta import stream_assembled_deltas  # noqa: E402
from core import sse_reasoning_heartbeat as hb  # noqa: E402
from core.stdio_resident import codex_protocol_fsm as fsm  # noqa: E402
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


def test_heartbeat_interval_clamped_below_vibe_idle_window() -> None:
    assert hb.heartbeat_interval_s({}) == hb.DEFAULT_INTERVAL_S < 300.0
    assert hb.MAX_INTERVAL_S < 300.0, "F-015: верх клампа строго меньше idle-окна Vibe"
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "1"}) == hb.MIN_INTERVAL_S
    )
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "9999"})
        == hb.MAX_INTERVAL_S
    )
    assert (
        hb.heartbeat_interval_s({hb.HEARTBEAT_INTERVAL_ENV: "bad"})
        == hb.DEFAULT_INTERVAL_S
    )


def test_heartbeat_text_is_never_empty() -> None:
    assert hb.heartbeat_text({}) == hb.DEFAULT_TEXT
    assert hb.heartbeat_text({hb.HEARTBEAT_TEXT_ENV: "  "}) == hb.DEFAULT_TEXT
    assert hb.heartbeat_text({hb.HEARTBEAT_TEXT_ENV: "thinking"}) == "thinking"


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


def _heartbeat_gate(handler: _GateFakeHandler, *, defer_zc: bool, child_alive: bool = True) -> object:
    from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate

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
    assert gate.allow_keepalive(heartbeat=True) is False  # type: ignore[attr-defined]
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
    assert gate.allow_keepalive() is False  # type: ignore[attr-defined]
    assert handler.responses == []
    assert gate.allow_keepalive(heartbeat=True) is True  # type: ignore[attr-defined]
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
    assert zc_gate.allow_keepalive(heartbeat=True) is False  # type: ignore[attr-defined]
    assert zc_handler.responses == []
    dead_handler = _GateFakeHandler()
    dead_gate = _heartbeat_gate(dead_handler, defer_zc=False, child_alive=False)
    assert dead_gate.allow_keepalive(heartbeat=True) is False  # type: ignore[attr-defined]
    assert dead_handler.responses == []
