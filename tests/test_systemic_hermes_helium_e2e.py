"""Systemic L2/L3/OPEN-09 E2E tests for Hermes/Helium 4 defect classes (W01-W08)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, cast

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, AgyConfigResolver, AgyConfigSnapshot  # noqa: E402
from adapters.agy_resume_guard import ResumeStreamTainted  # noqa: E402
from adapters.agy_turn_resume import AgyTurnResume, CommitTarget, ResumeAttempt, ResumeRequest  # noqa: E402
from adapters.stdio_drivers.agy_pool_session import PoolTurnStream  # noqa: E402
from core.agy_conversation_store import AgyConversationStore, ConversationRecord  # noqa: E402
from core.agy_native_early_stop import AGY_NATIVE_TOOL_EARLY_STOP_FLAG, NATIVE_TOOL_EARLY_STOP_ERR, EpochEarlyStopLatch  # noqa: E402
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, shape_fingerprint  # noqa: E402
from core.backend_adapter import TurnContext, TurnResult  # noqa: E402
from core.backend_routing_models import Usage  # noqa: E402
from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_HTTP_STATUS  # noqa: E402
from core.lossless_chunker import encode_user_ndjson_frame  # noqa: E402
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, LosslessLimits  # noqa: E402
from core.lossless_delivery_capacity import REASON_MAX_CHUNKS_EXCEEDED, evaluate_delivery_capacity, resolve_limit_source  # noqa: E402
from core.resident_identity import ResidentIdentity, ResidentRequestError  # noqa: E402
from core.stdio_resident.protocol_driver import DecodedChunk  # noqa: E402
from core.tool_emulation import TOOL_CALL_CLOSE, TOOL_CALL_OPEN, LiveParserError, StreamNormalizer, build_tool_schemas  # noqa: E402
from core.tool_eof_multi_recovery import FLAG_KEY as EOF_RECOVERY_FLAG  # noqa: E402
from core.turn_error_outcome import FLAG_EARLY_STOP_ISOLATION, TurnErrorClass, classify_turn_failure  # noqa: E402

_CANARY: Final[str] = "CANARY_SECRET_SYSTEMIC_W08"
_SIZE_17: Final[int] = 1_470_156
_SIZE_39: Final[int] = 3_468_101
_SCHEMAS = build_tool_schemas([
    {"type": "function", "function": {"name": "bash", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "other", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "test_poc", "parameters": {"type": "object", "properties": {"interpreter": {"type": "string"}, "script": {"type": "string"}, "timeout_s": {"type": "integer"}}, "required": ["interpreter", "script"], "additionalProperties": False}}},
])
_B721_WIRE: Final[str] = f'{TOOL_CALL_OPEN}{{"arguments":{{"interpreter":"python3","name":"test_poc","script":"print(1)","timeout_s":10}}}}{TOOL_CALL_CLOSE}'
_G7826_WIRE: Final[str] = f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"echo \x00broken"}}}} {TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"pwd"}}}}'
_PV01_TOOL: Final[str] = f'{TOOL_CALL_OPEN}{{"name":"bash","tool":"other","arguments":{{"command":"echo 1"}}}}'
_PV01_TOOL_NAME: Final[str] = f'{TOOL_CALL_OPEN}{{"name":"bash","tool_name":"other","arguments":{{"command":"echo 1"}}}}'
_PV01_EXTRA: Final[str] = f'{TOOL_CALL_OPEN}{{"name":"bash","extra":1,"arguments":{{"command":"echo 1"}}}}'
_POS_TWO: Final[str] = f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"ls"}}}} {TOOL_CALL_OPEN}{{"name":"bash","id":"c2","arguments":{{"command":"pwd"}}}}'
_EXPECTED_TWO: Final[list[dict[str, Any]]] = [{"name": "bash", "arguments": {"command": "ls"}}, {"name": "bash", "arguments": {"command": "pwd"}}]

@dataclass(frozen=True, slots=True)
class _NormOutcome:
    status: str
    error_kind: str
    dispatched: list[dict[str, Any]]

class _FakeDriver:
    def __init__(self, chunks: list[DecodedChunk], terminal_idx: set[int]) -> None:
        self._chunks, self._terminal_idx, self.calls = chunks, terminal_idx, 0
    def decode_line(self, line: str) -> DecodedChunk:
        del line
        idx = self.calls
        self.calls += 1
        return self._chunks[idx] if idx < len(self._chunks) else DecodedChunk("", "", [], False, False, {}, None)
    def is_terminal(self, line: str, chunk: DecodedChunk | None) -> bool:
        del line, chunk
        return (self.calls - 1) in self._terminal_idx

class _SpyLease:
    def __init__(self) -> None:
        self.successes, self.failures, self.discards = 0, 0, []
    def record_success(self) -> None:
        self.successes += 1
    def record_failure(self) -> None:
        self.failures += 1
    def record_discard(self, reason: str = "") -> None:
        self.discards.append(reason)

class _SpyTracker:
    def __init__(self) -> None:
        self.start_failures: list[tuple[str, str]] = []
    def record_start_success(self, model_id: str) -> None:
        del model_id
    def record_start_failure(self, model_id: str, reason: str) -> None:
        self.start_failures.append((model_id, reason))

def _clamped_encoder(text: str) -> bytes:
    encoded = encode_user_ndjson_frame(text)
    if len(encoded) > HARD_FRAME_CLAMP_BYTES:
        raise ResidentRequestError(OVERFLOW_HTTP_STATUS, OVERFLOW_ERROR_CODE, "frame clamp exceeded")
    return encoded

def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)

def _refresh_snapshot(resolver: AgyConfigResolver, expected_chunks: int) -> AgyConfigSnapshot:
    snap = resolver.snapshot()
    if snap.lossless.max_chunks != expected_chunks:
        assert resolver.reload().ok
        snap = resolver.snapshot()
    return snap

def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))]

def _run_norm(wire: str, mode: str) -> _NormOutcome:
    step = len(wire) if mode == "1chunk" else (1 if mode == "1byte" else 7)
    dispatched: list[dict[str, Any]] = []
    norm = StreamNormalizer(on_tool_call=dispatched.append, strict_live=True, tool_schemas=_SCHEMAS)
    assert norm._parser is not None
    norm._parser.configure_json_repair(True)
    try:
        for i in range(0, len(wire), step):
            norm.feed(wire[i : i + step])
        norm.finish()
    except LiveParserError as exc:
        return _NormOutcome("error", exc.error_kind, dispatched)
    return _NormOutcome("ok", "", dispatched)

@pytest.mark.parametrize(
    ("total_bytes", "need", "max_chunks", "allowed", "status"),
    [
        (_SIZE_17, 17, 16, False, 413), (_SIZE_17, 17, 32, True, None), (_SIZE_17, 17, 64, True, None),
        (_SIZE_39, 39, 16, False, 413), (_SIZE_39, 39, 32, False, 413), (_SIZE_39, 39, 64, True, None),
    ],
)
def test_w01_capacity_147mb_and_347mb_matrix(
    total_bytes: int, need: int, max_chunks: int, allowed: bool, status: int | None
) -> None:
    prompt = _CANARY + ("a" * (total_bytes - len(_CANARY)))
    decision = evaluate_delivery_capacity(
        prompt, single_frame_encoder=_clamped_encoder, limits=LosslessLimits(max_chunks=max_chunks), limit_source="file"
    )
    assert (decision.allowed, decision.http_status, decision.required_chunks_at_least, decision.truncated) == (allowed, status, need, False)
    assert decision.chunk_count == (need if allowed else 0)
    if not allowed:
        payload = decision.to_error_payload()
        assert payload["reason"] == REASON_MAX_CHUNKS_EXCEEDED and payload["truncated"] is False
        assert _CANARY not in json.dumps(payload)

def test_w02_config_rcu_lkg_shadowing_and_open09_p95_p99(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    _write_atomic(cfg, json.dumps({"lossless_max_chunks": 16}))
    resolver = AgyConfigResolver(tmp_path, env={AGY_DYNAMIC_CONFIG_ENV: str(cfg)})
    assert resolver.snapshot().lossless.max_chunks == 16
    for target in (32, 64):
        _write_atomic(cfg, json.dumps({"lossless_max_chunks": target}))
        assert _refresh_snapshot(resolver, target).lossless.max_chunks == target
    _write_atomic(cfg, "{broken-json")
    assert resolver.snapshot().lossless.max_chunks == 64
    bad = resolver.reload()
    assert not bad.ok and bad.kept_previous and resolver.snapshot().lossless.max_chunks == 64
    _write_atomic(cfg, json.dumps({"lossless_max_chunks": 64}))
    env_shadow = {AGY_DYNAMIC_CONFIG_ENV: str(cfg), "AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "32"}
    assert AgyConfigResolver(tmp_path, env=env_shadow).snapshot().lossless.max_chunks == 32
    assert resolve_limit_source(env_shadow, {"lossless_max_chunks": 64}) == ("env", True)
    assert resolve_limit_source({}, {"lossless_max_chunks": 64}) == ("file", False)
    stat_ms: list[float] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        os.stat(cfg)
        resolver.snapshot()
        stat_ms.append((time.perf_counter_ns() - t0) / 1e6)
    prompt_64k, frame_ms = "x" * 64_000, []
    for _ in range(50):
        t0 = time.perf_counter_ns()
        d = evaluate_delivery_capacity(prompt_64k, single_frame_encoder=_clamped_encoder, limits=resolver.snapshot().lossless)
        assert d.allowed and not d.truncated
        frame_ms.append((time.perf_counter_ns() - t0) / 1e6)
    stat_p95, stat_p99 = _percentile(stat_ms, 0.95), _percentile(stat_ms, 0.99)
    frame_p95, frame_p99 = _percentile(frame_ms, 0.95), _percentile(frame_ms, 0.99)
    print(f"OPEN-09 stat_rcu p95={stat_p95:.3f}ms p99={stat_p99:.3f}ms | framing p95={frame_p95:.3f}ms p99={frame_p99:.3f}ms")
    assert stat_p99 <= 50.0 and frame_p99 <= 50.0

def test_w03_w04_w06_w08_early_stop_latch_error_kind_and_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(AGY_DYNAMIC_CONFIG_ENV, raising=False)
    monkeypatch.delenv("AGY_DYNAMIC_CONFIG_PATH", raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv(AGY_NATIVE_TOOL_EARLY_STOP_FLAG, "true")
    driver = _FakeDriver([DecodedChunk("", "", [{"name": "bash"}], False, False, {}, None)], {1})
    stream = PoolTurnStream(TurnContext("gemini-4-helium", "low", "hi", emulate_tools=True), None, threading.Lock(), lambda: True)
    assert stream._consume_line(cast(Any, driver), '{"type":"tool_call"}\n') is False
    turn_res_off = stream.finish()
    assert turn_res_off.err == NATIVE_TOOL_EARLY_STOP_ERR and turn_res_off.error_kind == ""
    monkeypatch.setenv("BRIDGE_EARLY_STOP_ISOLATION_ENABLED", "true")
    turn_res = stream.fail(NATIVE_TOOL_EARLY_STOP_ERR)
    assert turn_res.err == NATIVE_TOOL_EARLY_STOP_ERR and turn_res.error_kind == NATIVE_TOOL_EARLY_STOP_ERR
    assert PoolTurnStream(TurnContext("gemini-4-helium", "low", "hi"), None, threading.Lock(), lambda: True).fail(NATIVE_TOOL_EARLY_STOP_ERR).error_kind == NATIVE_TOOL_EARLY_STOP_ERR
    latch = EpochEarlyStopLatch(max_attempts=2, clock=lambda: 100.0)
    assert latch.record_early_stop("ep-w08") is False and latch.record_early_stop("ep-w08") is True and latch.is_latched("ep-w08") is True
    assert classify_turn_failure(turn_res.error_kind, error_text=turn_res.err, isolate_early_stop=True).error_class is TurnErrorClass.MODEL_BEHAVIOR_EARLY_STOP
    assert classify_turn_failure(turn_res.error_kind, error_text=turn_res.err, isolate_early_stop=False).penalize_model is True
    assert classify_turn_failure("infra_error", error_text="agy crash", isolate_early_stop=True).penalize_model is True
    out = {"rc": turn_res.rc, "error": turn_res.err, "error_kind": turn_res.error_kind}
    for flag, payload, exp_fail in (("true", out, 0), ("false", out, 1), ("true", {"rc": 1, "error": "agy crash", "error_kind": "infra_error"}, 1)):
        monkeypatch.setenv(FLAG_EARLY_STOP_ISOLATION, flag)
        lease, tracker = _SpyLease(), _SpyTracker()
        monkeypatch.setattr(server, "_PENALTY_TRACKER", tracker)
        server.Handler._record_turn_outcome(cast(Any, lease), payload, {"code": 502}, "gemini-4-helium")
        assert lease.failures == exp_fail and len(tracker.start_failures) == exp_fail

@pytest.mark.parametrize(
    ("wire", "exp_status", "exp_kind", "exp_calls"),
    [
        (_PV01_TOOL, "error", "unclosed_tool_call", []),
        (_PV01_TOOL_NAME, "error", "unclosed_tool_call", []),
        (_PV01_EXTRA, "error", "unclosed_tool_call", []),
        (_B721_WIRE, "error", "malformed_tool_call", []),
        (_G7826_WIRE, "error", "unclosed_tool_call", []),
        (_POS_TWO, "ok", "", _EXPECTED_TWO),
    ],
)
def test_w05_w07_pv01_b721_g7826_chunk_invariance(
    monkeypatch: pytest.MonkeyPatch, wire: str, exp_status: str, exp_kind: str, exp_calls: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv(EOF_RECOVERY_FLAG, "true")
    expected = _NormOutcome(exp_status, exp_kind, exp_calls)
    assert all(_run_norm(wire, mode) == expected for mode in ("1chunk", "1byte", "7byte"))

def test_w08_pool_stream_exit_timeout_pre_commit_vs_post_write() -> None:
    sent: list[tuple[str, str]] = []
    def _writer(kind: str, text: str) -> bool:
        sent.append((kind, text))
        return True
    pre_stream = PoolTurnStream(TurnContext("m", "low", "p"), _writer, threading.Lock(), lambda: True)
    assert pre_stream._acc.emitted is False and pre_stream.fail("exit_timeout").err == "exit_timeout"
    post_stream = PoolTurnStream(TurnContext("m", "low", "p"), _writer, threading.Lock(), lambda: True)
    drv = _FakeDriver([DecodedChunk("partial", "", [], False, False, {}, None)], set())
    assert post_stream._consume_line(cast(Any, drv), '{"type":"delta"}\n') is True
    assert post_stream._acc.emitted is True and post_stream.fail("exit_timeout").err == "exit_timeout"

def test_w08_resume_exit_timeout_and_post_write_zero_blind_retry(tmp_path: Path) -> None:
    ident = ResidentIdentity("p", "c1", False, "k1", "t1", "s", "sub", "scoped-w08")
    ctx = TurnContext("m", "low", "[user]\nu1", cwd=str(tmp_path), emulate_tools=True, resident_identity=ident, conversation_ephemeral=False)
    fp = shape_fingerprint(TurnShape(ctx.model, ctx.effort, str(tmp_path), True, (ctx.tool_schemas, None)))
    ckpt = make_checkpoint("[user]\nu1", fp, build_echo("ok"))
    store = AgyConversationStore()
    store.commit(("scoped-w08", fp), ConversationRecord("cid-1", ckpt, 10), expected_epoch=store.epoch)
    resume = AgyTurnResume(store, enabled=lambda: True, v2_enabled=lambda: False, exit_grace_s=0.01)
    req = ResumeRequest(ctx, "[user]\nu1\n\n[assistant]\nok\n\n[user]\nu2", str(tmp_path), False)
    pre_calls, post_calls = 0, 0
    def _exec_pre(att: ResumeAttempt) -> TurnResult:
        nonlocal pre_calls
        pre_calls += 1
        if pre_calls == 1:
            assert att.is_resume is True
            raise BrokenPipeError("pre_commit_drop")
        assert att.is_resume is False
        return TurnResult(state="done", rc=0, text="replayed", usage=Usage(12, 4))
    def _exec_post(att: ResumeAttempt) -> TurnResult:
        nonlocal post_calls
        post_calls += 1
        att.mark_emitted()
        raise BrokenPipeError("post_write_drop")
    assert resume.run(req, _exec_pre).text == "replayed" and pre_calls == 2
    store.commit(("scoped-w08", fp), ConversationRecord("cid-2", ckpt, 10), expected_epoch=store.epoch)
    with pytest.raises(ResumeStreamTainted):
        resume.run(req, _exec_post)
    assert post_calls == 1
    target = CommitTarget(store, ("scoped-w08", fp), fp, "[user]\nu1", store.epoch, 0, False, lambda: True, 0.01)
    hanging = cast(Any, SimpleNamespace(wait=lambda timeout: (_ for _ in ()).throw(subprocess.TimeoutExpired("agy", timeout))))
    assert target.commit(hanging, ConversationRecord("cid-3", ckpt, 15)) == "exit_timeout"
