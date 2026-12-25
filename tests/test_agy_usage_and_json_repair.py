"""Регрессия: usage agy (снимок хода против счётчика сессии) и JSON-ремонт live-моста."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_runtime import AgyRuntime
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.backend_adapter import TurnContext, TurnResult, Usage
from core.http_usage import nonstream_wire_usage
from core.lossless_turn_delivery import SyntheticAckGate
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.stdio_resident.usage_extract import extract_agy_usage
from core.tool_emulation import LiveParserError
from core.turn_usage import TurnUsage, UsageScope
from core.turn_usage_accumulator import UsageAccumulator
from core.turn_usage_result import turn_usage_of
from core.usage_wire import build_turn_wire_usage


def _usage(inp: int, out: int, think: int, cached: int, total: int) -> dict[str, int]:
    return {
        "input_tokens": inp, "output_tokens": out, "thinking_tokens": think,
        "cache_read_tokens": cached, "total_tokens": total,
    }


# Числа сняты с живого NDJSON `agy.real` (два хода одной conversation_id).
_STEP_1 = _usage(29072, 37, 35, 0, 29109)
_RESULT_1 = _usage(29072, 37, 35, 0, 29109)
_STEP_2 = _usage(2439, 27, 25, 26878, 2466)
_RESULT_2 = _usage(31511, 64, 60, 26878, 31575)
_TURN_1 = TurnUsage(29072, 37, 0, None, 35, "agy_stream_json")
_TURN_2 = TurnUsage(29317, 27, 26878, None, 25, "agy_stream_json")


def _step_line(step_index: int, usage: dict[str, int], state: str = "DONE") -> str:
    step = {
        "step_index": step_index, "state": state, "step_type": "agent_response",
        "text_delta": "ok", "usage": usage,
    }
    return json.dumps({"event": "step_update", "step_update": step})


def _result_line(usage: dict[str, int], num_turns: int | None) -> str:
    result: dict[str, object] = {"conversation_id": "c-1", "response": "ok", "usage": usage}
    if num_turns is not None:
        result["num_turns"] = num_turns
    return json.dumps({"type": "result", "event": "result", "result": result})


def _accumulate(lines: list[str]) -> TurnUsage | None:
    driver, accumulator = AgyStreamJsonDriver(), UsageAccumulator()
    for line in lines:
        chunk = driver.decode_line(line)
        assert chunk is not None
        _ = accumulator.observe(chunk.usage)
    return accumulator.current


def _consume(lines: list[str], *, emulate: bool) -> TurnResult:
    runtime = AgyRuntime.__new__(AgyRuntime)
    ctx = SimpleNamespace(
        emulate_tools=emulate, tool_schemas=None, tool_choice=None, on_activity=None,
    )
    snap = SimpleNamespace(tool_call_cap_cutoff_enabled=False, max_tool_calls=0)
    return runtime._consume(  # pyright: ignore[reportPrivateUsage]
        (cast("TurnContext", cast("object", ctx)), None),
        cast("AgyConfigSnapshot", cast("object", snap)),
        SyntheticAckGate(0),
        cast("Iterator[str]", iter(lines)),
        AgyStreamJsonDriver(),
    )


@pytest.mark.parametrize(
    ("step_index", "step", "result", "num_turns", "expected"),
    [(1, _STEP_1, _RESULT_1, 1, _TURN_1), (4, _STEP_2, _RESULT_2, 2, _TURN_2)],
)
def test_captured_turns_accumulate_per_turn_usage(
    step_index: int, step: dict[str, int], result: dict[str, int],
    num_turns: int, expected: TurnUsage,
) -> None:
    lines = [_step_line(step_index, step), _result_line(result, num_turns)]
    assert _accumulate(lines) == expected


@pytest.mark.parametrize("emulate", [True, False])
def test_runtime_turn_two_exports_cached_wire_usage(
    emulate: bool, caplog: pytest.LogCaptureFixture
) -> None:
    result = _consume([_step_line(4, _STEP_2), _result_line(_RESULT_2, 2)], emulate=emulate)
    turn_usage = turn_usage_of(result)
    assert turn_usage == _TURN_2
    assert result.usage == Usage(29317, 27, 26878, None)
    expected_wire = {
        "prompt_tokens": 29317, "completion_tokens": 27, "total_tokens": 29344,
        "prompt_tokens_details": {"cached_tokens": 26878},
    }
    assert turn_usage is not None
    wire = build_turn_wire_usage(turn_usage)
    assert {key: wire[key] for key in expected_wire} == expected_wire

    def legacy(*_args: object) -> dict[str, object]:
        raise AssertionError("legacy wire path must not be used when turn_usage is present")

    with caplog.at_level(logging.WARNING):
        out = {"turn_usage": turn_usage, "usage": {}}
        assert nonstream_wire_usage(out, legacy) == wire
    assert "usage_cache_inconsistent" not in caplog.text


def test_cumulative_result_alone_is_not_exported() -> None:
    line = _result_line(_RESULT_2, 2)
    chunk = AgyStreamJsonDriver().decode_line(line)
    assert chunk is not None and chunk.usage is not None
    assert chunk.usage.scope is UsageScope.SESSION_COUNTER
    assert _accumulate([line]) is None
    result = _consume([line], emulate=False)
    assert turn_usage_of(result) is None
    assert result.usage == Usage()


@pytest.mark.parametrize("num_turns", [1, None])
def test_single_turn_result_stays_turn_snapshot(num_turns: int | None) -> None:
    assert _accumulate([_result_line(_RESULT_1, num_turns)]) == _TURN_1


def test_unfinished_step_usage_is_ignored() -> None:
    chunk = AgyStreamJsonDriver().decode_line(_step_line(4, _STEP_2, state="ACTIVE"))
    assert chunk is not None
    assert chunk.usage is None


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 100, "output_tokens": 40, "thinking_tokens": 10},
        _usage(100, 40, 10, 0, 150),
        _usage(100, 40, 41, 0, 140),
    ],
)
def test_reasoning_stays_additive_without_inclusive_proof(usage: dict[str, int]) -> None:
    update = extract_agy_usage({"usage": usage})
    assert update is not None
    assert update.output_includes_reasoning is False


_BROKEN_CALL = '<tool_call>{"name":"bash","arguments":{"command":"printf ok"}}"</tool_call>'


def _isolate_repair_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enabled: bool) -> None:
    config = tmp_path / "dynamic_config.json"
    _ = config.write_text(json.dumps({"BRIDGE_TOOL_JSON_REPAIR_ENABLED": enabled}))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(config))
    monkeypatch.delenv("BRIDGE_TOOL_JSON_REPAIR_ENABLED", raising=False)


def _run_bridge(raw: str) -> TurnResult:
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=None)
    _ = bridge.on_sse_event("content", raw)
    result = bridge.finalize()
    return cast("TurnResult", cast("object", result))


def test_live_bridge_repairs_tool_json_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_repair_flag(monkeypatch, tmp_path, True)
    calls = _run_bridge(_BROKEN_CALL).tool_calls
    assert [(c.function.name, json.loads(c.function.arguments)) for c in calls] == [
        ("bash", {"command": "printf ok"})
    ]


def test_live_bridge_kill_switch_rejects_broken_tool_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_repair_flag(monkeypatch, tmp_path, False)
    with pytest.raises(LiveParserError):
        _ = _run_bridge(_BROKEN_CALL)
