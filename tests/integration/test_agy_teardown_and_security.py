"""Integration tests for bounded teardown, lossless slot cleanup, framing, and security."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_runtime.chunk_delivery_adapter import deliver_chunked_prompt
from agy_runtime.lossless_streaming_delivery import finalize_delivery_exception
from agy_runtime.persistent_run_hooks import drain_run_stderr
from agy_runtime.persistent_worker_config import compute_env_digest
from agy_runtime.process_admission_guard import ProcessAdmissionGuard, is_pgid_alive
from core.agy_launch_policy import PolicyConfig, decide_launch
from core.agy_path_guard import is_sensitive_path
from core.agy_stderr_filter import filter_agy_stderr_lines
from core.lossless_contracts import LosslessLimits
from core.lossless_delivery_policy import ChunkDeliveryOptions


def test_finalize_delivery_exception_releases_lossless_slot_held() -> None:
    torndown: list[object] = []
    guard = SimpleNamespace(teardown_process=lambda p: torndown.append(p))
    run = SimpleNamespace(
        _lossless_slot_held=True,
        _persistent_mode=False,
        _persistent_lease=None,
        _lossless_guard=guard,
        proc=object(),
        _lossless_channel=None,
        tag="test",
    )
    res = finalize_delivery_exception(run, RuntimeError("boom"))
    assert res.ok is False
    assert len(torndown) == 1


def test_poc4f_detached_setsid_child_teardown_bounded_and_orphan_free() -> None:
    guard = ProcessAdmissionGuard(max_concurrency=1, max_queue=0, kill_grace_s=10.0)
    script = (
        "import os, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'], "
        "start_new_session=True); "
        "print(p.pid, flush=True); "
        "time.sleep(40)"
    )
    proc = guard.spawn_isolated([sys.executable, "-c", script])
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline().decode("utf-8").strip())
    t0 = time.monotonic()
    clean = guard.teardown_process(proc)
    elapsed = time.monotonic() - t0
    assert clean is True
    assert elapsed <= 2.3
    assert is_pgid_alive(proc.pid) is False
    try:
        os.kill(child_pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
    if alive:
        os.kill(child_pid, 9)
    assert alive is False


def test_chunk_delivery_framed_correlates_ack_and_rejects_error_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED", "1")
    guard = ProcessAdmissionGuard(max_concurrency=1, max_queue=0, kill_grace_s=0.5)
    # Stub child reads stdin frames and emits valid ACK for chunk 0, then error result for chunk 1
    child_code = (
        "import json, sys; "
        "lines = []; "
        "\nfor raw in sys.stdin:\n"
        "    obj = json.loads(raw)\n"
        "    txt = obj['message']['content'][0]['text']\n"
        "    if 'FINAL' in txt:\n"
        "        break\n"
        "    idx = len(lines)\n"
        "    lines.append(txt)\n"
        "    nonce = txt.split('nonce=')[1].split()[0]\n"
        "    if idx == 0:\n"
        "        print(json.dumps({'type':'result','epoch':9,'chunk_index':0,'nonce':nonce}), flush=True)\n"
        "    else:\n"
        "        print(json.dumps({'type':'result','is_error':True,'epoch':9,'chunk_index':1,'nonce':nonce}), flush=True)\n"
    )
    proc = guard.spawn_isolated([sys.executable, "-c", child_code])
    limits = LosslessLimits(
        lossless_enabled=True,
        safe_frame_bytes=1024,
        max_chunks=8,
        chunk_ack_timeout_s=1.0,
        kill_grace_s=0.5,
    )
    opts = ChunkDeliveryOptions(chunk_ack_timeout_s=0.6, request_id="r-1", log_fn=lambda _m: None, epoch=9)
    res = deliver_chunked_prompt(proc, "abc " * 700, limits, guard, options=opts)
    guard.teardown_process(proc)
    assert res.ok is False


def test_env_digest_isolates_policy_and_stderr_filter_is_dual_channel() -> None:
    d_ask = compute_env_digest(
        "ask", False, "/tmp/h", policy_segment=decide_launch("ask", "ask", False, PolicyConfig()).policy_digest_segment
    )
    d_agent = compute_env_digest(
        "agent", False, "/tmp/h", policy_segment=decide_launch("agent", "auto", False, PolicyConfig()).policy_digest_segment
    )
    assert d_ask != d_agent

    import re
    from io import BytesIO

    benign = b"warning: --mode plan has no effect while slash command expansion is disabled.\n"
    err = b"fatal: upstream rejected\n"
    err_box: list[str] = []
    run = SimpleNamespace(
        proc=SimpleNamespace(stderr=BytesIO(benign + err)),
        _note_capacity_line=lambda _l: None,
        err_box=err_box,
    )
    drain_run_stderr(run, re.compile(r"NODE_TLS_REJECT_UNAUTHORIZED"))
    assert err_box == ["fatal: upstream rejected"]

    kept, dropped = filter_agy_stderr_lines([benign.decode().strip(), err.decode().strip()])
    assert kept == ["fatal: upstream rejected"]
    assert dropped == 1


def test_sensitive_path_guard_for_dsh_home(tmp_path: Path) -> None:
    dsh_dir = tmp_path / ".dsh"
    dsh_dir.mkdir()
    assert is_sensitive_path(os.path.realpath(str(dsh_dir)), (str(dsh_dir),))[0] is True
