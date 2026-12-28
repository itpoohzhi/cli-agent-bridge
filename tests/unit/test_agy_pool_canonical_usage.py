"""Контракт usage быстрого пула на кадрах AGY без запуска CLI."""

from __future__ import annotations

import json

import pytest

from adapters.agy_turn_stream import AgyTurnStream
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from core.backend_adapter import TurnContext, Usage
from core.backend_routing_models import TurnEvent
from core.turn_usage import UsageScope, UsageUpdate
from core.turn_usage_result import make_turn_result, turn_usage_of
from core.usage_wire import build_turn_wire_usage


def _step(**usage: int) -> str:
    step = {
        "step_index": 4,
        "state": "DONE",
        "step_type": "agent_response",
        "text_delta": "private step",
        "usage": usage,
    }
    return json.dumps({"event": "step_update", "step_update": step})


def _result(*, num_turns: int = 1, **usage: int) -> str:
    result = {"response": "private answer", "num_turns": num_turns, "usage": usage}
    return json.dumps({"type": "result", "event": "result", "result": result})


_DETAILED = _step(input_tokens=20, output_tokens=5, cache_read_tokens=70, thinking_tokens=3)
_THIN = _result(input_tokens=20, output_tokens=5)
_ZERO = _result(input_tokens=20, output_tokens=5, cache_read_tokens=0, thinking_tokens=0)
_INVALID = _result(input_tokens=-1, output_tokens=5)

# Второй ход из tests/test_agy_usage_and_json_repair.py, включая сумму сессии.
_STEP_2 = _step(
    input_tokens=2439, output_tokens=27, cache_read_tokens=26878, thinking_tokens=25,
    total_tokens=2466,
)
_SESSION = _result(
    num_turns=2, input_tokens=31511, output_tokens=64, cache_read_tokens=26878,
    thinking_tokens=60, total_tokens=31575,
)


def _decode(driver: AgyStreamJsonDriver, line: str) -> UsageUpdate:
    chunk = driver.decode_line(line)
    assert chunk is not None and chunk.usage is not None
    return chunk.usage


def _track(*lines: str) -> PoolTurnUsageTracker:
    driver = AgyStreamJsonDriver()
    tracker = PoolTurnUsageTracker()
    for line in lines:
        tracker.observe(_decode(driver, line))
    return tracker


def _wire(tracker: PoolTurnUsageTracker) -> dict[str, object]:
    result = tracker.build_result("private answer", "private reasoning")
    usage = turn_usage_of(result)
    assert usage is not None and usage == tracker.current
    return build_turn_wire_usage(usage)


def test_additive_cache_and_reasoning() -> None:
    update = _decode(AgyStreamJsonDriver(), _DETAILED)
    assert not update.input_includes_cache and not update.output_includes_reasoning
    tracker = PoolTurnUsageTracker()
    tracker.observe(update)
    assert _wire(tracker) == {
        "prompt_tokens": 90,
        "completion_tokens": 8,
        "total_tokens": 98,
        "prompt_tokens_details": {"cached_tokens": 70},
        "completion_tokens_details": {"reasoning_tokens": 3},
    }


def test_second_turn_keeps_step_snapshot_after_session_result() -> None:
    tracker = _track(_STEP_2, _SESSION)
    assert _wire(tracker) == {
        "prompt_tokens": 29317,
        "completion_tokens": 27,
        "total_tokens": 29344,
        "prompt_tokens_details": {"cached_tokens": 26878},
        "completion_tokens_details": {"reasoning_tokens": 25},
    }
    assert tracker.build_result("", "").usage == Usage(29317, 27, 26878, None)
    assert tracker.diagnostics_projection()["scope"] == "turn_snapshot"


def test_cache_smaller_than_uncached_input_is_still_additive() -> None:
    tracker = _track(_step(input_tokens=20, output_tokens=5, cache_read_tokens=10))
    assert _wire(tracker) == {
        "prompt_tokens": 30,
        "completion_tokens": 5,
        "total_tokens": 35,
        "prompt_tokens_details": {"cached_tokens": 10},
    }


@pytest.mark.parametrize(
    "lines",
    [(_THIN,), (_DETAILED, _THIN)],
    ids=["absent", "step_details_plus_thin_terminal"],
)
def test_absent_details_do_not_inherit_earlier_values(lines: tuple[str, ...]) -> None:
    assert _wire(_track(*lines)) == {
        "prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25,
    }


def test_explicit_zero_details_are_present() -> None:
    assert _wire(_track(_ZERO)) == {
        "prompt_tokens": 20,
        "completion_tokens": 5,
        "total_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 0},
    }


def test_session_only_has_no_turn_usage() -> None:
    update = _decode(AgyStreamJsonDriver(), _SESSION)
    assert update.scope is UsageScope.SESSION_COUNTER
    tracker = PoolTurnUsageTracker()
    tracker.observe(update)
    assert tracker.current is None
    result = tracker.build_result("answer", "")
    assert turn_usage_of(result) is None and result.usage == Usage()
    assert tracker.diagnostics_projection() == {
        "presence": False,
        "scope": "session_counter",
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
        "reasoning_tokens": None,
        "req_id": "",
        "lane": "fast_pool",
        "ordinal": None,
    }


def test_ack_and_missing_updates_are_noops_before_and_after_real_snapshot() -> None:
    driver = AgyStreamJsonDriver()
    tracker = PoolTurnUsageTracker()
    initial = tracker.diagnostics_projection()
    for line in (_DETAILED, _SESSION):
        tracker.observe(_decode(driver, line), is_synthetic=True)
    tracker.observe(None)
    assert tracker.current is None and tracker.diagnostics_projection() == initial
    tracker.observe(_decode(driver, _THIN))
    tracker.observe(_decode(driver, _DETAILED), is_synthetic=True)
    tracker.observe(None)
    assert _wire(tracker) == {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}


def test_successive_turns_do_not_share_counters() -> None:
    first = _track(_DETAILED)
    before = _wire(first)
    second = PoolTurnUsageTracker()
    assert second.current is None
    second.observe(_decode(AgyStreamJsonDriver(), _THIN))
    assert _wire(second) == {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}
    assert _wire(first) == before


def test_diagnostics_only_expose_canonical_counts_and_safe_labels() -> None:
    tracker = _track(_step(
        input_tokens=20, output_tokens=5, cache_read_tokens=70, cache_creation_tokens=4,
        thinking_tokens=3,
    ))
    _ = tracker.build_result("private answer", "private reasoning")
    assert tracker.diagnostics_projection(req_id="req-1", lane="pool", ordinal=2) == {
        "presence": True,
        "scope": "turn_snapshot",
        "input_tokens": 94,
        "output_tokens": 8,
        "cache_read_tokens": 70,
        "cache_creation_tokens": 4,
        "reasoning_tokens": 3,
        "req_id": "req-1",
        "lane": "pool",
        "ordinal": 2,
    }
    unsafe = tracker.diagnostics_projection(req_id=_SESSION, lane="private\nanswer")
    assert unsafe["req_id"] == unsafe["lane"] == ""


@pytest.mark.parametrize(
    "lines",
    [(), (_DETAILED,), (_STEP_2, _SESSION), (_SESSION,), (_DETAILED, _THIN),
     (_ZERO,), (_DETAILED, _INVALID)],
    ids=["empty", "additive", "historical", "session_only", "thin", "zero", "invalid_late"],
)
def test_parity_with_cold_turn_stream(lines: tuple[str, ...]) -> None:
    driver = AgyStreamJsonDriver()
    cold = AgyTurnStream(TurnContext(model="test", effort="", prompt=""))
    pool = PoolTurnUsageTracker()
    for line in lines:
        update = _decode(driver, line)
        cold.observe_usage(update)
        pool.observe(update)
    cold.delta("reasoning_content", "thinking")
    cold.delta("content", "answer")
    events = (TurnEvent("reasoning", "thinking"), TurnEvent("content", "answer"))
    assert pool.build_result("answer", "thinking", events=events) == cold.result()


def test_result_forwards_tool_calls_and_events() -> None:
    tracker = _track(_DETAILED)
    calls = ({"id": "call-1", "function": {"name": "lookup", "arguments": "{}"}},)
    events = (TurnEvent("reasoning", "thinking"),)
    result = tracker.build_result("", "thinking", tool_calls=calls, events=events)
    assert result == make_turn_result(
        "", "thinking", tracker.current, tool_calls=calls, events=events
    )
