"""W0 red-repro: Phase A ACK wait must slide on progress lines (idle window), not be a static wall timer.

Детерминированно (L1): управляемый fake Popen + виртуальные часы (`adapter.time` и `adapter.queue`
подменены через monkeypatch), без реальных сокетов/процессов и без `time.sleep`.
Импортируются только существующие модули; на base_revision тесты 1 и 3 падают assertion-ом.
"""

from __future__ import annotations

import json
import os
import queue
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "bridges" / "agy-bridge") not in sys.path:
    sys.path.append(str(_REPO_ROOT / "bridges" / "agy-bridge"))

from agy_runtime import chunk_delivery_adapter as adapter  # noqa: E402
from core.lossless_chunker import iter_ndjson_frames  # noqa: E402
from core.lossless_contracts import DEFAULT_KILL_GRACE_S, LosslessLimits  # noqa: E402
from core.lossless_delivery_policy import (  # noqa: E402
    MAX_ACK_PHASE_DEADLINE_S,
    ChunkDeliveryOptions,
    ack_phase_deadline_s,
    resolve_delivery_timeouts,
)
from core.lossless_fsm import SessionState  # noqa: E402

ACK_TIMEOUT_S = 60.0
PROGRESS_STEP_S = 30.0
EPOCH = 24
SAFE_FRAME_BYTES = 4096
Script = list[tuple[float, str]]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _ScriptedQueue:
    """Stand-in for queue.Queue: items carry a virtual arrival time; empty polls advance the clock."""

    def __init__(self, clock: _Clock, script: Script) -> None:
        self._clock = clock
        self._script = deque(sorted(script, key=lambda it: it[0]))

    def put(self, _item: object) -> None:
        return None  # вывод реального pump-потока игнорируется (fake stdout сразу EOF)

    def get(self, timeout: float) -> str:
        clock = self._clock
        if self._script and self._script[0][0] <= clock.now + timeout:
            at, line = self._script.popleft()
            clock.now = max(clock.now, at)
            return line
        clock.now += timeout
        raise queue.Empty


class _Pipe:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def readline(self) -> bytes:
        return b""


class _FakePopen:
    def __init__(self) -> None:
        self.stdin = _Pipe()
        self.stdout = _Pipe()


class _Guard:
    def __init__(self) -> None:
        self.teardowns = 0

    def teardown_process(self, _proc: object, **_kw: object) -> bool:
        self.teardowns += 1
        return True


def _progress(until_s: float) -> Script:
    steps = int(until_s // PROGRESS_STEP_S)
    return [
        (PROGRESS_STEP_S * i, json.dumps({"type": "thinking", "delta": f"p{i}"}))
        for i in range(1, steps + 1)
    ]


def _ack(index: int, at: float) -> tuple[float, str]:
    ev = {"type": "result", "status": "success", "epoch": EPOCH, "chunk_index": index}
    return (at, json.dumps(ev))


def _prompt_and_frames(
    size: int = SAFE_FRAME_BYTES * 2 + 512,
) -> tuple[str, list[object]]:
    prompt = "x" * size
    frames = list(
        iter_ndjson_frames(
            prompt, safe_frame_bytes=SAFE_FRAME_BYTES, max_chunks=16, epoch=EPOCH
        )
    )
    assert len(frames) >= 3
    return prompt, list(frames)


def _run(
    monkeypatch: pytest.MonkeyPatch,
    script_fn: object,
    ack_s: float = ACK_TIMEOUT_S,
    prompt_size: int = SAFE_FRAME_BYTES * 2 + 512,
) -> tuple[adapter.ChunkDeliveryResult, _Clock, _Guard, list[str], int]:
    prompt, frames = _prompt_and_frames(prompt_size)
    clock, guard, logs = _Clock(), _Guard(), []
    script: Script = script_fn(frames)  # type: ignore[operator]
    monkeypatch.setattr(adapter, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(
        adapter,
        "queue",
        SimpleNamespace(Queue=lambda: _ScriptedQueue(clock, script), Empty=queue.Empty),
    )
    limits = LosslessLimits(
        safe_frame_bytes=SAFE_FRAME_BYTES, max_chunks=16, chunk_ack_timeout_s=ack_s
    )
    opts = ChunkDeliveryOptions(
        chunk_ack_timeout_s=ack_s, request_id="req_w0", log_fn=logs.append, epoch=EPOCH
    )
    res = adapter.deliver_chunked_prompt(
        _FakePopen(), prompt, limits, guard, options=opts
    )  # type: ignore[arg-type]
    return res, clock, guard, logs, len(frames)


def _progress_then_acks(frames: list[object]) -> Script:
    last = 150.0
    acks = [
        _ack(int(getattr(f, "index")), last + 5.0 + i)
        for i, f in enumerate(frames[:-1])
    ]
    return _progress(last) + acks


def test_phase_a_sliding_ack_survives_progress_beyond_idle_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res, clock, guard, logs, n_chunks = _run(monkeypatch, _progress_then_acks)
    assert n_chunks >= 3
    assert res.ok is True, (res.reason, res.state)
    assert clock.now > ACK_TIMEOUT_S  # прогресс реально шёл дольше статического окна
    assert res.state is not SessionState.FAILED
    assert guard.teardowns == 0
    assert not any("chunk_ack_timeout" in line for line in logs)


def test_phase_a_silent_timeout_still_triggers_chunk_ack_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res, clock, guard, logs, _n = _run(monkeypatch, lambda _frames: [])
    assert res.ok is False
    assert res.reason == "chunk_ack_timeout"
    assert guard.teardowns == 1
    assert (
        ACK_TIMEOUT_S <= clock.now < ACK_TIMEOUT_S + 1.0
    )  # тишина не маскируется скользящим окном
    assert any("chunk_ack_timeout" in line for line in logs)


def test_phase_a_sliding_capped_by_phase_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res, clock, guard, logs, n_chunks = _run(
        monkeypatch, lambda _frames: _progress(1200.0)
    )
    ceiling = ack_phase_deadline_s(n_chunks, ACK_TIMEOUT_S, DEFAULT_KILL_GRACE_S)
    assert res.ok is False
    assert res.reason == "chunk_ack_timeout"
    assert guard.teardowns == 1
    assert any("chunk_ack_timeout" in line for line in logs)
    assert ACK_TIMEOUT_S < clock.now <= ceiling + 1.0, (
        clock.now,
        ceiling,
    )  # RISK-001: скольжение ограничено потолком


def test_phase_a_silence_timeout_honors_env_clamp_and_preserves_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout_s = resolve_delivery_timeouts(os.environ).chunk_ack_timeout_s
    res, clock, guard, logs, _n = _run(monkeypatch, lambda _frames: [], ack_s=timeout_s)
    assert res.ok is False
    assert res.reason == "chunk_ack_timeout"
    assert res.receipt is not None and res.receipt.chunk_index == 0
    assert res.had_progress is False
    assert guard.teardowns == 1
    assert timeout_s <= clock.now < timeout_s + 1.0, (clock.now, timeout_s)
    assert any("chunk_ack_timeout" in line for line in logs)


def test_phase_a_kill_switch_off_restores_fixed_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED", "0")
    res, clock, guard, logs, _n = _run(monkeypatch, _progress_then_acks)
    assert res.ok is False
    assert res.reason == "chunk_ack_timeout"
    assert res.sliding_resets == 0
    assert guard.teardowns == 1
    assert ACK_TIMEOUT_S <= clock.now < ACK_TIMEOUT_S + 1.0, clock.now
    assert any("chunk_ack_timeout" in line for line in logs)


def test_phase_a_kill_switch_off_exceeds_phase_ceiling_when_each_ack_within_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED", "0")

    def acks(frames: list[object]) -> Script:
        return [
            _ack(int(getattr(f, "index")), 59.0 * (i + 1))
            for i, f in enumerate(frames[:-1])
        ]

    res, clock, guard, logs, n_chunks = _run(
        monkeypatch, acks, prompt_size=SAFE_FRAME_BYTES * 11 + 512
    )
    assert n_chunks == 12
    assert res.ok is True, (res.reason, res.state)
    assert res.chunks_delivered == 11
    assert res.reason == ""
    assert clock.now > MAX_ACK_PHASE_DEADLINE_S
    assert guard.teardowns == 0
    assert not any(
        "ack_phase_timeout" in ln or "chunk_ack_timeout" in ln for ln in logs
    )
