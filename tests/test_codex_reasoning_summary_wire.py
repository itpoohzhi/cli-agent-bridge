"""L1-регрессии инцидента req_1b4dea97c6091a1f: reasoning-сводки Codex v2 и скользящее окно.

Инцидент: Mistral Vibe на [Codex] GPT-6.1 Sol High рвался по StreamStalledError 720s,
мост :9882 — 502 idle_timeout 840s: turn/start уходил без параметра summary, app-server
не стримил reasoning-сводки, ход без content-чанков не продвигал ни first_progress,
ни idle-дедлайн. Требуем: summary в turn/start (конфигурируемо, fail-closed) и
скольжение окна от reasoning-чанков (инвариант Sliding Activity Window из AGENTS.md).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.stdio_resident.codex_protocol_fsm as fsm  # noqa: E402
from core.stdio_resident.codex_reasoning_summary import (  # noqa: E402
    DEFAULT_REASONING_SUMMARY,
    REASONING_SUMMARY_ENV,
    VALID_REASONING_SUMMARIES,
    enrich_reasoning_summary_params,
    resolve_reasoning_summary,
)
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk  # noqa: E402
from core.stdio_resident.runtime_wire import _useful_activity_kind  # noqa: E402
from core.stdio_resident.turn_deadlines import _TurnDeadlines  # noqa: E402
from core.timeout_ladder import ActivityKind  # noqa: E402
from core.stdio_resident.turn_stream import TurnStreamAssembler  # noqa: E402

SOL = "gpt-6.1-sol"
EV, PH, EF = fsm.EventKind, fsm.ProtocolPhase, fsm.EffectKind


def _boot_turn(
    *, summary: str | None = "auto"
) -> tuple[fsm.ProtocolState, dict[str, object]]:
    """IDLE -> INITIALIZED -> THREAD_READY -> START_TURN; вернуть кадр turn/start."""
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
    assert s.phase is PH.THREAD_READY and s.thread_id == "thr-1"
    payload: dict[str, object] = {"prompt": "PING", "model": SOL, "effort": "high"}
    if summary is not None:
        payload["summary"] = summary
    s, effects = fsm.transition(s, fsm.ProtocolEvent(EV.START_TURN, payload))
    frame = next(e.payload for e in effects if e.kind is EF.SEND_FRAME)
    # Биндим turnId (FSM-корреляция дельт: turnId обязателен для summaryTextDelta).
    s, _ = fsm.transition(
        s,
        fsm.ProtocolEvent(
            EV.SERVER_FRAME,
            {"id": s.pending_request_id, "result": {"turn": {"id": "t1"}}},
        ),
    )
    assert s.turn_id == "t1" and s.phase is PH.TURN_ACTIVE
    return s, dict(frame)


def _summary_delta(
    s: fsm.ProtocolState, text: str, item_id: str = "i1"
) -> fsm.TransitionResult:
    frame = {
        "method": "item/reasoning/summaryTextDelta",
        "params": {
            "threadId": s.thread_id,
            "turnId": s.turn_id,
            "itemId": item_id,
            "delta": text,
        },
    }
    return fsm.transition(s, fsm.ProtocolEvent(EV.SERVER_FRAME, frame))


def test_turn_start_wire_carries_summary_param() -> None:
    """Корень инцидента: turn/start обязан нести summary (интерфейс app-server v2)."""
    _s, frame = _boot_turn(summary="auto")
    params = frame["params"]
    assert isinstance(params, dict)
    assert params["summary"] == "auto"


def test_turn_start_without_summary_keeps_backward_compat() -> None:
    """Явное отсутствие summary в payload не добавляет ключ (обратная совместимость)."""
    _s, frame = _boot_turn(summary=None)
    params = frame["params"]
    assert isinstance(params, dict)
    assert "summary" not in params


def test_turn_start_summary_none_disables_streaming() -> None:
    """Явное 'none' — штатный kill-switch стриминга reasoning-сводок."""
    _s, frame = _boot_turn(summary="none")
    params = frame["params"]
    assert isinstance(params, dict)
    assert params["summary"] == "none"


@pytest.mark.parametrize("value", sorted(VALID_REASONING_SUMMARIES))
def test_resolver_accepts_all_wire_values(value: str) -> None:
    assert resolve_reasoning_summary(value) == value


def test_resolver_default_is_auto() -> None:
    assert DEFAULT_REASONING_SUMMARY == "auto"
    assert resolve_reasoning_summary(None, env={}) == "auto"


def test_resolver_env_override() -> None:
    env = {REASONING_SUMMARY_ENV: "concise"}
    assert resolve_reasoning_summary(None, env=env) == "concise"
    assert resolve_reasoning_summary("detailed", env=env) == "detailed"


def test_resolver_fail_closed_on_invalid_values() -> None:
    with pytest.raises(ValueError):
        resolve_reasoning_summary("verbose")
    with pytest.raises(ValueError):
        resolve_reasoning_summary(None, env={REASONING_SUMMARY_ENV: "sometimes"})


@pytest.mark.parametrize("bad", [1, 0, False, True, [], {}, 3.5])
def test_resolver_rejects_non_string_values(bad: object) -> None:
    """F-001@seat-1/F-001@seat-3 (C1): нестроковое explicit — не отсутствие, а ValueError."""
    with pytest.raises(ValueError):
        resolve_reasoning_summary(bad, env={})
    with pytest.raises(ValueError):
        resolve_reasoning_summary(None, env={REASONING_SUMMARY_ENV: bad})  # type: ignore[dict-item]


def test_resolver_keeps_absence_semantics() -> None:
    assert resolve_reasoning_summary(None, env={}) == "auto"
    assert resolve_reasoning_summary("", env={}) == "auto"
    assert resolve_reasoning_summary("  ", env={}) == "auto"


@pytest.mark.parametrize("bad", [1, 0, False, True, [], {}, 3.5, "verbose"])
def test_fsm_rejects_invalid_summary_before_wire(bad: object) -> None:
    """F-002@seat-1 (C2): недопустимое summary — ValueError до отправки кадра turn/start."""
    with pytest.raises(ValueError):
        _boot_turn(summary=bad)  # type: ignore[arg-type]


def test_fsm_empty_string_summary_keeps_absence() -> None:
    """Пустая строка в payload — отсутствие настройки: ключа `summary` в кадре нет."""
    _s, frame = _boot_turn(summary="")
    params = frame["params"]
    assert isinstance(params, dict)
    assert "summary" not in params


def test_enrich_reasoning_summary_params_sets_wire_field() -> None:
    params = enrich_reasoning_summary_params({"prompt": "PING"}, explicit=None, env={})
    assert params["summary"] == "auto"
    params = enrich_reasoning_summary_params(
        {"prompt": "PING"}, explicit="none", env={}
    )
    assert params["summary"] == "none"


def test_summary_delta_flows_to_reasoning_chunk_and_sse_lane() -> None:
    """item/reasoning/summaryTextDelta -> DecodedChunk.reasoning -> SSE reasoning_content."""
    s, _ = _summary_delta(_boot_turn()[0], "рассуждаю")
    _s2, effects = _summary_delta(s, "шаг 2", item_id="i2")
    delta_effects = [e for e in effects if e.kind is EF.EMIT_DELTA]
    assert delta_effects, "FSM обязан эмитить reasoning_summary-дельты"
    chunk = codex_v2_effects_to_chunk(
        tuple(effects), {"method": "item/reasoning/summaryTextDelta"}
    )
    assert chunk is not None and chunk.reasoning == "шаг 2"

    assembler = TurnStreamAssembler(usage_enabled=False)
    sse = assembler.process_chunk(chunk)
    assert sse.reasoning_content == "шаг 2"


def test_reasoning_chunks_slide_activity_window_and_first_progress() -> None:
    """Инцидент 720s/840s: ход с одними reasoning-чанками не рвёт ни idle, ни first_progress."""
    now = 1000.0
    dl = _TurnDeadlines(
        idle_s=600.0,
        safety_deadline=now + 1800.0,
        first_progress_deadline=now + 840.0,
        idle_deadline=now + 600.0,
    )
    chunk = codex_v2_effects_to_chunk(
        (
            fsm.ProtocolEffect(
                EF.EMIT_DELTA, {"channel": "reasoning_summary", "delta": "думаю"}
            ),
        ),
        {"method": "item/reasoning/summaryTextDelta"},
    )
    assert chunk is not None and chunk.reasoning
    assert _useful_activity_kind(chunk, False) is ActivityKind.REASONING

    # 700 секунд размышлений: reasoning-чанки приходят чаще окна, дедлайн скользит.
    for t in (now + 100, now + 300, now + 500, now + 700):
        dl.record_useful(t, ActivityKind.REASONING)
        assert dl.next_timeout(t) > 0, (
            "idle-дедлайн обязан продвигаться от reasoning-чанков"
        )
    assert dl.has_progress, "first_progress обязан сниматься reasoning-чанком"
    assert dl.idle_deadline > now + 600.0
