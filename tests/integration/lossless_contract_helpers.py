"""Shared stubs and helpers for agy-bridge lossless contract integration tests."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGY_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(AGY_DIR) not in sys.path:
    sys.path.append(str(AGY_DIR))

from agy_runtime.chunk_delivery_adapter import ChunkDeliveryResult  # noqa: E402
from agy_runtime.chunk_delivery_adapter import deliver_chunked_prompt  # noqa: E402
from agy_runtime.lossless_delivery_sync import FinalTurnContext  # noqa: E402
from agy_runtime.lossless_delivery_sync import LosslessDeliveryChannel  # noqa: E402
from agy_runtime.lossless_prompt_facade import prepare_run_lossless_state  # noqa: E402
from agy_runtime.lossless_streaming_delivery import stream_final_turn  # noqa: E402
from agy_runtime.process_admission_guard import (  # noqa: E402
    ProcessAdmissionGuard,
    is_pgid_alive,
)
from core.lossless_chunk_framing import iter_framed_ndjson_frames  # noqa: E402
from core.lossless_contracts import LosslessLimits  # noqa: E402
from core.lossless_delivery_policy import ChunkDeliveryOptions  # noqa: E402
from core.lossless_fsm import SessionState  # noqa: E402

_ECHO_STUB = (
    "import hashlib, json, sys\n"
    "parts = []\n"
    "for raw in sys.stdin:\n"
    "    if not raw.strip(): continue\n"
    "    parts.append(json.loads(raw)['message']['content'][0]['text'])\n"
    "    sha = hashlib.sha256(''.join(parts).encode('utf-8')).hexdigest()\n"
    "    sys.stdout.write(json.dumps({'type':'result','chunks':len(parts),'sha256':sha})+'\\n')\n"
    "    sys.stdout.flush()\n"
)

_MULTILINE_STUB = (
    "import json, sys\n"
    "idx = 0\n"
    "for raw in sys.stdin:\n"
    "    if not raw.strip(): continue\n"
    "    idx += 1\n"
    "    sys.stdout.write(json.dumps({'type':'step_update','chunk':idx,'text':'part'})+'\\n')\n"
    "    sys.stdout.write(json.dumps({'type':'result','chunk':idx})+'\\n')\n"
    "    sys.stdout.flush()\n"
)


class _FakeRun:
    def __init__(self) -> None:
        self._stop_watch = threading.Event()
        self._proc_done = threading.Event()
        self.proc = None


class _FakeHandler:
    def __init__(self) -> None:
        self.sent: list[tuple[int, dict[str, object]]] = []

    def _send(self, code: int, payload: dict[str, object]) -> None:
        self.sent.append((code, payload))


def _load_agy_server() -> ModuleType:
    name = "agy_server_lossless_test_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, AGY_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_cold_hermes_messages() -> tuple[list[dict[str, str]], list[str]]:
    markers = [f"MK_{i:02d}" for i in range(1, 13)]
    block = 'Кириллица "quoted"\nline\\slash 🚀 — ' * 40
    msgs: list[dict[str, str]] = [
        {"role": "system", "content": "SYS " + ("S" * 83_410)}
    ]
    for mk in markers:
        msgs.append({"role": "user", "content": f"[{mk}] " + block * 11})
        msgs.append({"role": "assistant", "content": f"ack {mk}"})
    msgs.append({"role": "user", "content": "FINAL_REQUEST_MARKER"})
    return msgs, markers


def _setup_lossless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_conc: str, max_q: str
) -> tuple[ModuleType, Path]:
    srv = _load_agy_server()
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(srv, "DYNAMIC_CONFIG_PATH", cfg)
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_ENABLED", "true")
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_MAX_CONCURRENCY", max_conc)
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_MAX_QUEUE", max_q)
    return srv, cfg


def _prep(srv: ModuleType, cfg: Path, run: object, prompt: str) -> str:
    return prepare_run_lossless_state(
        run,
        prompt,
        head_pruning_enabled=True,
        ensure_fit_fn=srv._ensure_prompt_fits_ndjson,
        ndjson_user_line_fn=srv._ndjson_user_line,
        config_path=cfg,
    )


_SLIDING_ENV = "AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED"
_FRAMING_ENV = "AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED"
_EPOCH = 7
_SAFE = 4096
_N_FRAMES = 5
# Fake CLI: ACKs synthetic frames (echoing epoch/chunk_index/nonce), reports pid+argv, final frame -> final result.
# argv: <n_total> <progress_step_s> <progress_total_s> [extra CLI args...]
_ACK_STUB = (
    "import json, os, re, sys, time\n"
    "n_total, step, total = int(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3])\n"
    "def emit(o):\n"
    "    o.update(pid=os.getpid(), argv=sys.argv[4:]); sys.stdout.write(json.dumps(o)+'\\n'); sys.stdout.flush()\n"
    "n = 0\n"
    "for raw in sys.stdin:\n"
    "    if not raw.strip(): continue\n"
    "    text = json.loads(raw)['message']['content'][0]['text']\n"
    "    if n == 0:\n"
    "        t0 = time.monotonic()\n"
    "        while time.monotonic() - t0 < total:\n"
    "            time.sleep(step); emit({'type': 'thinking', 'delta': 'p'})\n"
    "    m = re.search(r'nonce=([0-9a-f]+)', text)\n"
    f"    ev = {{'type': 'result', 'status': 'success', 'epoch': {_EPOCH}}}\n"
    "    if m: ev['nonce'] = m.group(1)\n"
    "    if n < n_total - 1: ev['chunk_index'] = n\n"
    "    else: ev['final'] = True; ev['frames'] = n + 1\n"
    "    emit(ev); n += 1\n"
)
_CLI_ARGS = ("--model", "fake-model", "--effort", "high")


def chunked_prompt() -> str:
    return "z" * (_SAFE * (_N_FRAMES - 1) + 700)


def _stub_argv(step_s: float, total_s: float) -> list[str]:
    return [
        sys.executable,
        "-c",
        _ACK_STUB,
        str(_N_FRAMES),
        str(step_s),
        str(total_s),
        *_CLI_ARGS,
    ]


def _collect_events(res: ChunkDeliveryResult, proc: object) -> list[dict[str, object]]:
    events = [json.loads(ln) for ln in res.stdout_lines if ln.startswith("{")]
    stdout = getattr(proc, "stdout", None)
    if res.ok and stdout:
        rest = stdout.read().decode().splitlines()
        events += [json.loads(ln) for ln in rest if ln.strip()]
    return events


def run_stub_delivery(
    ack_s: float, step_s: float = 0.0, total_s: float = 0.0
) -> tuple[ChunkDeliveryResult, list[str], list[dict[str, object]], float]:
    """Deliver the chunked prompt to the fake CLI; return (result, logs, events, elapsed_s)."""
    limits = LosslessLimits(
        safe_frame_bytes=_SAFE, max_chunks=16, chunk_ack_timeout_s=ack_s
    )
    guard, logs = ProcessAdmissionGuard(), []
    proc = guard.spawn_isolated(_stub_argv(step_s, total_s))
    pgid = proc.pid
    opts = ChunkDeliveryOptions(
        chunk_ack_timeout_s=ack_s, request_id="req_ct", log_fn=logs.append, epoch=_EPOCH
    )
    try:
        t0 = time.monotonic()
        res = deliver_chunked_prompt(
            proc, chunked_prompt(), limits, guard, options=opts
        )
        elapsed = time.monotonic() - t0
        events = _collect_events(res, proc)
    finally:
        guard.teardown_process(proc)
    assert not is_pgid_alive(pgid)
    return res, logs, events, elapsed


def _assert_ack_fields(acks: list[dict[str, object]], framing: str) -> None:
    assert [e["chunk_index"] for e in acks] == list(range(_N_FRAMES - 1))
    assert {e["epoch"] for e in acks} == {_EPOCH}
    assert {"nonce" in e for e in acks} == {framing == "1"}
    assert len({e.get("nonce") for e in acks}) == 1


def assert_k_minus_one_acks(events: list[dict[str, object]], framing: str) -> None:
    """VER-004: exactly K = N - 1 synthetic ACKs, one final frame, nonce iff framing."""
    acks = [e for e in events if e.get("type") == "result" and "chunk_index" in e]
    _assert_ack_fields(acks, framing)
    finals = [e for e in events if e.get("final")]
    assert len(finals) == 1 and finals[0]["frames"] == _N_FRAMES


def frame_envelope_shapes(framing: bool) -> set[tuple[object, ...]]:
    """Assert frame order/epoch/synthetic flags and return the set of envelope shapes."""
    kw = {"safe_frame_bytes": _SAFE, "max_chunks": 16, "epoch": _EPOCH}
    frames = list(
        iter_framed_ndjson_frames(
            chunked_prompt(), nonce="abc123def456", framing_enabled=framing, **kw
        )
    )
    assert len(frames) >= 3
    shapes: set[tuple[object, ...]] = set()
    for i, fr in enumerate(frames):
        ev = json.loads(fr.ndjson_bytes)
        content = ev["message"]["content"]
        kind = ev.get("type") or ev["event"]
        shapes.add((kind, ev["message"]["role"], content[0]["type"], len(content)))
        assert fr.index == i and fr.epoch == _EPOCH
        assert fr.is_synthetic is (i < len(frames) - 1)
    return shapes


def _phase_b_harness(
    base_calls: list[str],
) -> tuple[LosslessDeliveryChannel, FinalTurnContext, SimpleNamespace, "object"]:
    channel = LosslessDeliveryChannel()
    ctx = FinalTurnContext(
        channel,
        ProcessAdmissionGuard(),
        LosslessLimits(),
        ChunkDeliveryOptions(5.0, "req_po", lambda _m: None, epoch=1),
        2,
    )
    final_line = json.dumps({"type": "result", "status": "success", "epoch": 1})

    def base_iter(_run: object) -> Iterator[str]:
        base_calls.append("read")
        yield final_line

    return channel, ctx, SimpleNamespace(req_id="req_po", proc=None), base_iter


def publish_phase_a(channel: LosslessDeliveryChannel, *, ok: bool) -> None:
    state = SessionState.AWAITING_ACK if ok else SessionState.FAILED
    reason = "" if ok else "chunk_ack_timeout"
    res = ChunkDeliveryResult(ok, state, int(ok), False, (), reason=reason)
    channel.publish(res)


def start_phase_b(
    base_calls: list[str],
) -> tuple[LosslessDeliveryChannel, threading.Thread, list[str], threading.Event]:
    """Start a Phase B consumer thread; return (channel, worker, out, done)."""
    channel, ctx, run, base_iter = _phase_b_harness(base_calls)
    out: list[str] = []
    started, done = threading.Event(), threading.Event()

    def consume() -> None:
        started.set()
        out.extend(stream_final_turn(run, base_iter, ctx, wait_timeout_s=5.0))  # type: ignore[arg-type]
        done.set()

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    assert started.wait(2.0)
    return channel, worker, out, done
