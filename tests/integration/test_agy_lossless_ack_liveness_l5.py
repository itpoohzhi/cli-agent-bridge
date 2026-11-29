"""L5 (real subprocess) liveness tests for Phase A sliding ACK window (VER-003).

Fake CLI is spawned in an isolated PGID via ProcessAdmissionGuard.spawn_isolated; time is scaled
(1 virtual unit = SCALE seconds) so the whole module runs in well under 2 s.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bridges" / "agy-bridge") not in sys.path:
    sys.path.append(str(REPO_ROOT / "bridges" / "agy-bridge"))

from agy_runtime.chunk_delivery_adapter import (  # noqa: E402
    ChunkDeliveryResult,
    deliver_chunked_prompt,
)
from agy_runtime.lossless_delivery_sync import FinalTurnContext, LosslessDeliveryChannel  # noqa: E402
from agy_runtime.lossless_streaming_delivery import stream_final_turn  # noqa: E402
from agy_runtime.persistent_run_hooks import iter_run_stdout_lines  # noqa: E402
from agy_runtime.process_admission_guard import ProcessAdmissionGuard, is_pgid_alive  # noqa: E402
from core.lossless_chunker import iter_ndjson_frames  # noqa: E402
from core.lossless_contracts import LosslessLimits  # noqa: E402
from core.lossless_delivery_policy import ChunkDeliveryOptions, DeliveryHooks  # noqa: E402

SCALE = 0.002  # 1 virtual unit = 2 ms
IDLE_WINDOW_S = 60 * SCALE  # 0.12 s
PROGRESS_STEP_S = 30 * SCALE  # 0.06 s
PROGRESS_TOTAL_S = 200 * SCALE  # 0.40 s (> idle window, < phase ceiling)
KILL_GRACE_S = 1.5 * SCALE
SAFE_FRAME_BYTES = 4096
EPOCH = 24
N_CHUNKS = 7

_FAKE_CLI = r"""
import json, sys, time
step, total, epoch, n_total, silent = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5] == "1"
sys.stderr.write("ready\n"); sys.stderr.flush()

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()

n = 0
for raw in sys.stdin:
    if not raw.strip():
        continue
    if silent:
        time.sleep(60)
    if n == 0:
        t0 = time.monotonic()
        while time.monotonic() - t0 < total:
            time.sleep(step)
            emit({"type": "thinking", "delta": "p"})
    if n < n_total - 1:
        emit({"type": "result", "status": "success", "epoch": epoch, "chunk_index": n})
    else:
        emit({"type": "result", "status": "success", "epoch": epoch, "frames": n + 1, "final": True})
    n += 1
"""


def _prompt_and_limits() -> tuple[str, LosslessLimits]:
    prompt = "x" * (SAFE_FRAME_BYTES * 6 + 512)
    frames = list(
        iter_ndjson_frames(
            prompt, safe_frame_bytes=SAFE_FRAME_BYTES, max_chunks=16, epoch=EPOCH
        )
    )
    assert len(frames) == N_CHUNKS
    limits = LosslessLimits(
        safe_frame_bytes=SAFE_FRAME_BYTES,
        max_chunks=16,
        kill_grace_s=KILL_GRACE_S,
        chunk_ack_timeout_s=IDLE_WINDOW_S,
    )
    return prompt, limits


def _spawn(guard: ProcessAdmissionGuard, *, silent: bool) -> subprocess.Popen[bytes]:
    argv = [PROGRESS_STEP_S, PROGRESS_TOTAL_S, EPOCH, N_CHUNKS, 1 if silent else 0]
    proc = guard.spawn_isolated([sys.executable, "-c", _FAKE_CLI, *map(str, argv)])
    assert proc.stderr is not None
    assert (
        proc.stderr.readline().strip() == b"ready"
    )  # child is up: startup latency must not eat the idle window
    return proc


def _deliver(
    proc: subprocess.Popen[bytes],
    guard: ProcessAdmissionGuard,
    channel: LosslessDeliveryChannel,
    logs: list[str],
) -> tuple[ChunkDeliveryResult, FinalTurnContext]:
    prompt, limits = _prompt_and_limits()
    opts = ChunkDeliveryOptions(
        chunk_ack_timeout_s=IDLE_WINDOW_S,
        request_id="req_l5",
        log_fn=logs.append,
        epoch=EPOCH,
        hooks=DeliveryHooks(on_snapshot=channel.record_snapshot),  # type: ignore[arg-type]
    )
    res = deliver_chunked_prompt(proc, prompt, limits, guard, options=opts)
    channel.publish(res)
    return res, FinalTurnContext(channel, guard, limits, opts, N_CHUNKS)


def test_l5_progress_survives_idle_window_and_phase_b_streams_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED", raising=False)
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED", "1")
    guard, logs, channel = (
        ProcessAdmissionGuard(kill_grace_s=KILL_GRACE_S),
        [],
        LosslessDeliveryChannel(),
    )
    proc = _spawn(guard, silent=False)
    pgid = proc.pid
    try:
        res, ctx = _deliver(proc, guard, channel, logs)
        assert res.ok is True, (res.reason, res.state)
        assert res.reason == ""
        assert res.chunks_delivered == N_CHUNKS - 1
        assert res.had_progress is True
        assert res.sliding_resets > 0
        assert res.idle_window_s == IDLE_WINDOW_S
        assert not any("chunk_ack_timeout" in line for line in logs)
        run = SimpleNamespace(proc=proc, req_id="req_l5")
        out = list(
            stream_final_turn(run, iter_run_stdout_lines, ctx, wait_timeout_s=2.0)
        )
        assert len(out) == 1
        final = json.loads(out[0])
        assert (
            final["final"] is True and final["frames"] == N_CHUNKS
        )  # all 7 frames reached the fake CLI
    finally:
        guard.teardown_process(proc)
    assert not is_pgid_alive(pgid)


def test_l5_silent_cli_fails_at_idle_window_and_tears_down_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED", raising=False)
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED", "1")
    guard, logs, channel = (
        ProcessAdmissionGuard(kill_grace_s=KILL_GRACE_S),
        [],
        LosslessDeliveryChannel(),
    )
    proc = _spawn(guard, silent=True)
    pgid = proc.pid
    try:
        res, _ctx = _deliver(proc, guard, channel, logs)
        assert res.ok is False
        assert res.reason == "chunk_ack_timeout"
        assert res.receipt is not None and res.receipt.chunk_index == 0
        assert res.had_progress is False
        assert sum("event=teardown" in line for line in logs) == 1
        assert any("chunk_ack_timeout" in line for line in logs)
    finally:
        guard.teardown_process(proc)
    assert not is_pgid_alive(pgid)
