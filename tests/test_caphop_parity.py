"""Красные регрессионные тесты паритета лимитов tool_calls (AD-002, CAPHOP-001)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import Any, cast

import pytest

from adapters.passthrough_adapter import (
    AccumulatorOverflow,
    PassthroughLimits,
    ToolCallAccumulator,
)
from core.passthrough_tool_limits_policy import (
    HARD_TOOL_CALLS_CEILING,
    SAFE_ACCUMULATOR_FLOOR,
    PassthroughToolLimitsDecision,
    PassthroughToolLimitsInput,
    resolve_passthrough_tool_limits,
)
from core.passthrough_types import iter_sse_events


def _single_delta(index: int) -> dict[str, Any]:
    """Сформировать цельный delta-объект одного вызова инструмента."""
    return {
        "index": index,
        "id": f"call_{index}",
        "type": "function",
        "function": {"name": "read_file", "arguments": json.dumps({"idx": index})},
    }


def _sse_frame(deltas: list[dict[str, Any]]) -> bytes:
    """Упаковать список delta tool_calls в один SSE-кадр."""
    payload = {"choices": [{"index": 0, "delta": {"tool_calls": deltas}}]}
    return b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n"


def _build_sliced_sse_stream(count: int) -> bytes:
    """Собрать SSE-поток, где вызовы и их JSON-аргументы нарезаны фрагментами."""
    frames: list[bytes] = []
    args_by_index: list[str] = []
    for idx in range(count):
        args_by_index.append(json.dumps({"idx": idx, "tag": f"item_{idx:03d}"}))
        frames.append(
            _sse_frame(
                [
                    {
                        "index": idx,
                        "id": f"call_{idx}",
                        "type": "function",
                        "function": {"name": "read_file"},
                    }
                ]
            )
        )
    offsets = [0] * count
    step_cycle = (1, 2, 5, 3, 7)
    step_idx = 0
    while any(offsets[i] < len(args_by_index[i]) for i in range(count)):
        for idx in range(count):
            text = args_by_index[idx]
            pos = offsets[idx]
            if pos >= len(text):
                continue
            width = step_cycle[step_idx % len(step_cycle)]
            step_idx += 1
            piece = text[pos : pos + width]
            offsets[idx] = pos + len(piece)
            frames.append(
                _sse_frame([{"index": idx, "function": {"arguments": piece}}])
            )
    return b"".join(frames)


def _chunked_readline(raw: bytes, chunk_size: int) -> Callable[[int], bytes]:
    """Имитировать произвольную байтовую нарезку входного SSE-потока."""
    pos = 0
    buf = bytearray()

    def _readline(limit: int) -> bytes:
        nonlocal pos
        while b"\n" not in buf and pos < len(raw):
            buf.extend(raw[pos : pos + chunk_size])
            pos += chunk_size
        if not buf:
            return b""
        nl = buf.find(b"\n")
        end = min(limit, nl + 1 if nl != -1 else len(buf))
        out = bytes(buf[:end])
        del buf[:end]
        return out

    return _readline


def test_policy_constants_and_default_safe_floor() -> None:
    """Константы политики и пустой вход возвращают безопасный пол 64."""
    assert SAFE_ACCUMULATOR_FLOOR == 64
    assert HARD_TOOL_CALLS_CEILING == 512

    decision = resolve_passthrough_tool_limits(PassthroughToolLimitsInput())
    assert isinstance(decision, PassthroughToolLimitsDecision)
    assert decision.accumulator_max_keys == 64
    assert decision.max_parallel_calls == 64
    assert decision.winning_source == "safe_floor"
    assert decision.diagnostics == ()
    assert not hasattr(decision, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.accumulator_max_keys = 128  # type: ignore[misc]


@pytest.mark.parametrize(
    ("cap", "expected_sources"),
    [
        (64, {"safe_floor", "effective_agy_cap"}),
        (128, {"effective_agy_cap"}),
        (512, {"effective_agy_cap"}),
    ],
)
def test_policy_scales_with_effective_agy_cap(
    cap: int, expected_sources: set[str]
) -> None:
    """Политика выравнивает accumulator_max_keys и max_parallel_calls по cap."""
    decision = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(effective_agy_cap=cap)
    )
    assert decision.accumulator_max_keys == cap
    assert decision.max_parallel_calls >= cap
    assert decision.winning_source in expected_sources


def test_effective_agy_cap_elevates_explicit_floor_64_with_diagnostic() -> None:
    """При explicit_accumulator_floor=64 и effective_agy_cap=128 итог 128 + диагностика."""
    decision = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(
            effective_agy_cap=128,
            bridge_max_parallel_calls=64,
            explicit_accumulator_floor=64,
        )
    )
    assert decision.accumulator_max_keys == 128
    assert decision.max_parallel_calls >= 128
    assert decision.winning_source == "effective_agy_cap"
    assert isinstance(decision.diagnostics, tuple)
    assert len(decision.diagnostics) > 0
    assert all(isinstance(msg, str) and msg.strip() for msg in decision.diagnostics)


def test_policy_respects_higher_bridge_and_explicit_floors() -> None:
    """Более высокий bridge_max_parallel_calls или explicit_accumulator_floor побеждает."""
    bridge_wins = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(effective_agy_cap=128, bridge_max_parallel_calls=256)
    )
    assert bridge_wins.accumulator_max_keys == 256
    assert bridge_wins.max_parallel_calls == 256
    assert bridge_wins.winning_source == "bridge_max_parallel_calls"

    explicit_wins = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(
            effective_agy_cap=128, explicit_accumulator_floor=200
        )
    )
    assert explicit_wins.accumulator_max_keys == 200
    assert explicit_wins.max_parallel_calls >= 200
    assert explicit_wins.winning_source == "explicit_accumulator_floor"


@pytest.mark.parametrize(
    "field_name",
    [
        "effective_agy_cap",
        "bridge_max_parallel_calls",
        "explicit_accumulator_floor",
    ],
)
@pytest.mark.parametrize("bad_value", [513, 0, -1, True, False, "128"])
def test_policy_rejects_invalid_values_in_any_field(
    field_name: str, bad_value: object
) -> None:
    """Невалидные значения (513, 0, -1, bool, str) отклоняются через ValueError."""
    kwargs = cast(dict[str, Any], {field_name: bad_value})
    with pytest.raises(ValueError):
        resolve_passthrough_tool_limits(PassthroughToolLimitsInput(**kwargs))


@pytest.mark.parametrize("count", [128, 129])
def test_accumulator_accepts_policy_cap_without_premature_drop_at_64(
    count: int,
) -> None:
    """ToolCallAccumulator с лимитом из политики принимает 128 и 129 вызовов без сброса на 64."""
    decision = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(
            effective_agy_cap=count, explicit_accumulator_floor=64
        )
    )
    limits = PassthroughLimits(
        accumulator_max_keys=decision.accumulator_max_keys,
        max_parallel_calls=decision.max_parallel_calls,
    )
    acc = ToolCallAccumulator(limits)
    for idx in range(count):
        acc.add(0, [_single_delta(idx)])

    with pytest.raises(AccumulatorOverflow):
        acc.add(0, [_single_delta(count)])

    calls = acc.pop_choice(0)
    assert len(calls) == count
    assert [c["id"] for c in calls] == [f"call_{i}" for i in range(count)]
    assert json.loads(calls[-1]["function"]["arguments"]) == {"idx": count - 1}


@pytest.mark.parametrize("count", [128, 129])
@pytest.mark.parametrize("chunk_size", [7, 19, 53])
def test_accumulator_accepts_arbitrarily_sliced_sse_chunks(
    count: int, chunk_size: int
) -> None:
    """Произвольная нарезка SSE-чанков сохраняет все 128/129 уникальных вызовов."""
    decision = resolve_passthrough_tool_limits(
        PassthroughToolLimitsInput(
            effective_agy_cap=count, explicit_accumulator_floor=64
        )
    )
    limits = PassthroughLimits(
        accumulator_max_keys=decision.accumulator_max_keys,
        max_parallel_calls=decision.max_parallel_calls,
    )
    acc = ToolCallAccumulator(limits)
    raw_stream = _build_sliced_sse_stream(count)
    for _, data in iter_sse_events(_chunked_readline(raw_stream, chunk_size), 65536):
        if data is None:
            continue
        chunk = json.loads(data)
        for choice in chunk["choices"]:
            acc.add(choice["index"], choice["delta"]["tool_calls"])

    calls = acc.pop_choice(0)
    assert len(calls) == count
    assert [json.loads(c["function"]["arguments"])["idx"] for c in calls] == list(
        range(count)
    )
