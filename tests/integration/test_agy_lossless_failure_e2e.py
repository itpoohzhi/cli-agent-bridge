"""E2E (real subprocess): структурный провал lossless-доставки -> out -> тело ошибки + 1 строка телеметрии.

Fake CLI запускается в отдельной PGID через ProcessAdmissionGuard.spawn_isolated; в `finally` —
teardown и проверка отсутствия сирот (VER-010, AD-003, AD-007, AD-009).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGY_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(AGY_DIR) not in sys.path:
    sys.path.append(str(AGY_DIR))

from agy_runtime import lossless_failure_bridge  # noqa: E402
from agy_runtime.chunk_delivery_adapter import (  # noqa: E402
    ChunkDeliveryResult,
    deliver_chunked_prompt,
)
from agy_runtime.process_admission_guard import ProcessAdmissionGuard, is_pgid_alive  # noqa: E402
from core.lossless_contracts import LosslessLimits  # noqa: E402
from core.lossless_delivery_policy import ChunkDeliveryOptions  # noqa: E402

ACK_TIMEOUT_S = 0.15
KILL_GRACE_S = 0.05
REQ_ID = "req_e2e_failure"
ENV_DETAIL = "AGY_BRIDGE_LOSSLESS_FAILURE_DETAIL_ENABLED"

_SILENT_CLI = r"""
import sys, time
sys.stderr.write("ready\n"); sys.stderr.flush()
time.sleep(60)
"""
_DEAD_STDIN_CLI = r"""
import os, sys, time
sys.stderr.write("ready\n"); sys.stderr.flush()
os.close(0)
time.sleep(0.05)
"""


def _load_server() -> ModuleType:
    name = "agy_server_lossless_failure_e2e_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, AGY_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _failed_run(
    code: str, logs: list[str], guard: ProcessAdmissionGuard, pgid_box: list[int]
) -> tuple[SimpleNamespace, ChunkDeliveryResult]:
    proc: subprocess.Popen[bytes] = guard.spawn_isolated([sys.executable, "-c", code])
    pgid_box.append(proc.pid)
    assert proc.stderr is not None and proc.stderr.readline().strip() == b"ready"
    limits = LosslessLimits(
        safe_frame_bytes=4096,
        max_chunks=16,
        kill_grace_s=KILL_GRACE_S,
        chunk_ack_timeout_s=ACK_TIMEOUT_S,
    )
    opts = ChunkDeliveryOptions(
        chunk_ack_timeout_s=ACK_TIMEOUT_S,
        request_id=REQ_ID,
        log_fn=logs.append,
        epoch=1,
    )
    try:
        res = deliver_chunked_prompt(proc, "x" * 8192, limits, guard, options=opts)
    finally:
        guard.teardown_process(proc)
    run = SimpleNamespace(
        request_id=REQ_ID, _lossless_result=res, _lossless_options=opts
    )
    return run, res


def _failure_out() -> dict[str, object]:
    return {
        "state": "agy_error",
        "err": "error: interrupted",
        "request_id": REQ_ID,
        "text": "",
        "response_started": False,
        "tool_calls": [],
        "rc": 1,
    }


def _failure_lines(logs: list[str]) -> list[str]:
    return [
        ln
        for ln in logs
        if "lossless_event event=delivery_result" in ln
        and "record=lossless_failure" in ln
    ]


def _run_scenario(
    code: str, logs: list[str]
) -> tuple[dict[str, object], SimpleNamespace, ChunkDeliveryResult]:
    guard, pgids = ProcessAdmissionGuard(kill_grace_s=KILL_GRACE_S), []
    try:
        run, res = _failed_run(code, logs, guard, pgids)
        out = _failure_out()
        first = lossless_failure_bridge.attach_lossless_failure(out, run, logs.append)
        _ = lossless_failure_bridge.attach_lossless_failure(
            first, run, logs.append
        )  # идемпотентность
        return out, run, res
    finally:
        assert pgids and not is_pgid_alive(pgids[0])


def test_lossless_failure_telemetry_emitted_once_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_DETAIL, raising=False)
    logs: list[str] = []
    out, _run, res = _run_scenario(_SILENT_CLI, logs)
    assert res.ok is False and res.reason == "chunk_ack_timeout"
    assert res.receipt is not None and res.receipt.chunk_index == 0
    lines = _failure_lines(logs)
    assert len(lines) == 1, logs
    for token in (
        f"req_id={REQ_ID}",
        "reason=chunk_ack_timeout",
        "seq=0",
        "chunks_delivered=0",
        "had_progress=False",
        "out_bytes=0",
        "pre_commit=True",
        "phase=A",
        "idle_window_s=",
        "sliding_resets=0",
    ):
        assert token in lines[0], (token, lines[0])
    body = _load_server().Handler._error_body(out)
    assert body["code"] == "upstream_ack_timeout", body
    assert body["cancellation_subtype"] == "timeout", body
    assert "chunk_ack_timeout" in str(body["message"]) and "seq=0" in str(
        body["message"]
    ), body
    assert body["x_lossless_failure"]["pre_commit"] is True, body
    assert body["_status"] == 502, body


def test_lossless_failure_e2e_kill_switch_off_restores_legacy_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_DETAIL, "0")
    logs: list[str] = []
    out, _run, _res = _run_scenario(_SILENT_CLI, logs)
    body = _load_server().Handler._error_body(out)
    assert body["code"] == 502, body
    assert "x_lossless_failure" not in body, body


def test_lossless_failure_e2e_stdin_write_failed_preserves_code_and_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_DETAIL, raising=False)
    logs: list[str] = []
    out, _run, res = _run_scenario(_DEAD_STDIN_CLI, logs)
    assert res.ok is False and res.reason == "stdin_write_failed", (res.reason, logs)
    body = _load_server().Handler._error_body(out)
    assert body["code"] == "upstream_stdin_write_failed", body
    assert body["x_lossless_failure"]["reason"] == "stdin_write_failed", body
    lines = _failure_lines(logs)
    assert len(lines) == 1 and "reason=stdin_write_failed" in lines[0], logs
