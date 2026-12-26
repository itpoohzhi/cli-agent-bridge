from __future__ import annotations

import builtins
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import gc
import json
import socket
import subprocess
import time
import tracemalloc

import pytest

from core import agy_resume_plan
from core.agy_conversation_store import PromptCheckpoint
from core.agy_echo_projection import EchoCall, EchoPolicy, project_late_duplicates
from core.agy_resume_plan import (
    MAX_ECHO_CHARS,
    TurnShape,
    build_echo,
    make_checkpoint,
    select_delta,
    shape_fingerprint,
)

_PREFIX = "System: rules\nUser: run batch\n"
_ANSWER = "Running."
_FP = shape_fingerprint(TurnShape(model="m", effort="high", cwd="/w", emulate_tools=True, tools=([], "auto")))
_REPEATABLE = frozenset({"read"})
_ACTIVE = EchoPolicy(
    echo_dedup_mode="active",
    exact_tool_result_mode="active",
    repeatable_tool_names=_REPEATABLE,
)
_OFF = EchoPolicy(echo_dedup_mode="off", exact_tool_result_mode="off", repeatable_tool_names=_REPEATABLE)
_MIB = 1024 * 1024


@contextmanager
def _block_io() -> Iterator[None]:
    def _deny(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("unexpected I/O during echo projection")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(builtins, "open", _deny)
        mp.setattr(socket, "socket", _deny)
        mp.setattr(subprocess, "Popen", _deny)
        yield


def _echo_calls(count: int, unique_count: int) -> tuple[EchoCall, ...]:
    return tuple(
        EchoCall(f"c{i}", "read", json.dumps({"p": i % unique_count}, sort_keys=True, separators=(",", ":")))
        for i in range(count)
    )


def _tool_calls(count: int, unique_count: int) -> list[dict[str, object]]:
    return [
        {
            "id": f"c{i}",
            "type": "function",
            "function": {"name": "read", "arguments": json.dumps({"p": i % unique_count}, sort_keys=True, separators=(",", ":"))},
        }
        for i in range(count)
    ]


def _render_tail(count: int) -> str:
    calls = "\n".join(
        f'<tool_call>{{"arguments":{{"p":{i}}},"id":"c{i}","name":"read"}}</tool_call>' for i in range(count)
    )
    results = "".join(f"\n\n[tool result c{i}]\nok" for i in range(count))
    return f"\n\n[assistant]\n{_ANSWER}\n{calls}{results}\n\n[user]\nnext"


def _echo_payload_chars(echo: tuple[str, ...]) -> int:
    return sum(len(item.split(":", 1)[1]) for item in echo)


def _batch_ms(fn: Callable[[], object], repeats: int) -> float:
    start = time.process_time()
    for _ in range(repeats):
        fn()
    return (time.process_time() - start) * 1000.0 / repeats


def _peak_mib(fn: Callable[[], object]) -> float:
    gc.collect()
    tracemalloc.start()
    try:
        with _block_io():
            fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / _MIB


def _measure(fn: Callable[[], object], *, repeats: int = 1) -> tuple[float, float]:
    fn()
    gc.collect()
    with _block_io():
        elapsed_ms = _batch_ms(fn, repeats)
    return elapsed_ms, _peak_mib(fn)


def _measure_pair(
    first: Callable[[], object],
    second: Callable[[], object],
    *,
    repeats: int = 20,
    batches: int = 3,
) -> tuple[tuple[float, float], tuple[float, float]]:
    first()
    second()
    first_samples: list[float] = []
    second_samples: list[float] = []
    with _block_io():
        for idx in range(batches):
            gc.collect()
            if idx % 2 == 0:
                first_samples.append(_batch_ms(first, repeats))
                second_samples.append(_batch_ms(second, repeats))
            else:
                second_samples.append(_batch_ms(second, repeats))
                first_samples.append(_batch_ms(first, repeats))
    return (min(first_samples), _peak_mib(first)), (min(second_samples), _peak_mib(second))


def _run_e2e(
    tool_calls: list[dict[str, object]], prompt: str, *, policy: EchoPolicy
) -> agy_resume_plan.DeltaDecision:
    echo = build_echo(_ANSWER, tool_calls=tool_calls)
    assert echo
    checkpoint: PromptCheckpoint = make_checkpoint(_PREFIX, _FP, echo)
    return select_delta(prompt, _FP, checkpoint, policy=policy)


@pytest.mark.parametrize(("total", "unique"), [(100, 10), (500, 100)])
def test_mode_a_bounded_real_max_echo_chars(total: int, unique: int) -> None:
    assert MAX_ECHO_CHARS == 32_768
    tool_calls = _tool_calls(total, unique)
    echo = build_echo(_ANSWER, tool_calls=tool_calls)
    assert echo
    assert _echo_payload_chars(echo) <= MAX_ECHO_CHARS
    prompt = _PREFIX + _render_tail(unique)
    checkpoint = make_checkpoint(_PREFIX, _FP, echo)
    assert select_delta(prompt, _FP, checkpoint, policy=_OFF).reason == "echo_mismatch"
    active = select_delta(prompt, _FP, checkpoint, policy=_ACTIVE)
    assert active.reason == "resumed"
    assert active.dropped == total - unique
    assert active.dedup_candidate is True


@pytest.mark.parametrize("kind", ["dup", "uniq"])
def test_mode_b_project_late_duplicates_perf(kind: str) -> None:
    # (5000, 10000) keeps both sizes past CPython 3.14's 4x set resize threshold at len=4915.
    calls_small = _echo_calls(5000, 1 if kind == "dup" else 5000)
    calls_large = _echo_calls(10000, 1 if kind == "dup" else 10000)
    (ms_small, mib_small), (ms_large, mib_large) = _measure_pair(
        lambda: project_late_duplicates(calls_small, _REPEATABLE),
        lambda: project_late_duplicates(calls_large, _REPEATABLE),
        repeats=20,
        batches=3,
    )
    ratio = ms_large / ms_small if ms_small > 0 else float("inf")
    print(f"\nPERF proj_{kind}: 5000={ms_small:.3f}ms/{mib_small:.3f}MiB 10000={ms_large:.3f}ms/{mib_large:.3f}MiB ratio={ratio:.2f}")
    assert ms_small <= 100.0
    assert ms_large <= 100.0
    assert mib_small <= 2.0
    assert mib_large <= 2.0
    assert ratio <= 2.5


def test_mode_b_e2e_dup_perf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_resume_plan, "MAX_ECHO_CHARS", 10_000_000)
    calls_2500, prompt_2500 = _tool_calls(2500, 1), _PREFIX + _render_tail(1)
    calls_5000, prompt_5000 = _tool_calls(5000, 1), _PREFIX + _render_tail(1)
    ms_2500, mib_2500 = _measure(lambda: _run_e2e(calls_2500, prompt_2500, policy=_ACTIVE))
    ms_5000, mib_5000 = _measure(lambda: _run_e2e(calls_5000, prompt_5000, policy=_ACTIVE))
    decision = _run_e2e(calls_5000, prompt_5000, policy=_ACTIVE)
    ratio = ms_5000 / ms_2500 if ms_2500 > 0 else float("inf")
    print(f"\nPERF e2e_dup: 2500={ms_2500:.3f}ms/{mib_2500:.3f}MiB 5000={ms_5000:.3f}ms/{mib_5000:.3f}MiB ratio={ratio:.2f}")
    assert decision.reason == "resumed"
    assert decision.dropped == 4999
    assert ms_2500 <= 100.0
    assert ms_5000 <= 100.0
    assert mib_2500 <= 4.0
    assert mib_5000 <= 4.0
    assert ratio <= 2.5


def test_mode_b_e2e_uniq_perf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_resume_plan, "MAX_ECHO_CHARS", 10_000_000)
    calls_2500, prompt_2500 = _tool_calls(2500, 2500), _PREFIX + _render_tail(2500)
    calls_5000, prompt_5000 = _tool_calls(5000, 5000), _PREFIX + _render_tail(5000)
    ms_2500, mib_2500 = _measure(lambda: _run_e2e(calls_2500, prompt_2500, policy=_ACTIVE))
    ms_5000, mib_5000 = _measure(lambda: _run_e2e(calls_5000, prompt_5000, policy=_ACTIVE))
    decision = _run_e2e(calls_5000, prompt_5000, policy=_ACTIVE)
    ratio = ms_5000 / ms_2500 if ms_2500 > 0 else float("inf")
    print(f"\nPERF e2e_uniq: 2500={ms_2500:.3f}ms/{mib_2500:.3f}MiB 5000={ms_5000:.3f}ms/{mib_5000:.3f}MiB ratio={ratio:.2f}")
    assert decision.reason == "resumed"
    assert decision.dropped == 0
    assert ms_2500 <= 200.0
    assert ms_5000 <= 200.0
    assert mib_2500 <= 8.0
    assert mib_5000 <= 8.0
    assert ratio <= 2.5
