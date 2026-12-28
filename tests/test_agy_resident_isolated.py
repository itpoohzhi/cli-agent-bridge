"""W07 · VER-002/006. Изоляция резидентной доставки и опциональная проверка CLI."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapters.stdio_drivers import agy_frame_policy as frames
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_delivery import ChunkDeliveryContext, deliver_chunked_turn
from adapters.stdio_drivers.agy_pool_reap import xdg_env
from adapters.stdio_drivers.agy_pool_session import PoolTurnStream
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool, classify_eligibility
from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport, WorkerTransport
from core.agy_flag_config import resolve_agy_policy_from_snapshot
from core.agy_resident_chunking import ResidentDeliveryPlan, plan_resident_delivery
from core.agy_resident_home import PoolPolicy, ResidentHomeStore
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext, Usage
from core.lossless_chunk_framing import unwrap_framed_chunk_text
from core.lossless_contracts import LosslessLimits, resolve_lossless_limits
from core.resident_identity import ResidentRequestError
from core.turn_usage_result import turn_usage_of
from core.usage_wire import build_turn_wire_usage


@pytest.mark.parametrize("size", [98303, 98304, 98305])
def test_frame_boundaries(size: int) -> None:
    prefix = 'я"\n'
    overhead = len(frames.encode_checked_user_frame(prefix, None, set()))
    prompt = prefix + "x" * (size - overhead)
    measured = frames.measure_user_frame(prompt, None, set())
    assert measured.encoded_frame_bytes == size and measured.threshold_bytes == 98304
    if size <= 98304:
        encoded = frames.encode_checked_user_frame(prompt, None, set())
        assert measured.accepted and measured.fallback_category is None
        assert encoded == measured.frame_bytes and len(encoded) == size and encoded.endswith(b"\n")
        assert json.loads(encoded)["message"]["content"][0]["text"] == prompt
        return
    assert measured.accepted is False and measured.frame_bytes is None
    assert measured.fallback_category == "frame_oversize"
    with pytest.raises(ResidentRequestError) as caught:
        frames.encode_checked_user_frame(prompt, None, set())
    assert caught.value.http_status == 413 and caught.value.code == "context_length_exceeded"
    assert str(caught.value).startswith("Prompt is too long: exceeds the context window")


def test_frame_telemetry() -> None:
    unsafe = str(OSError("private token /tmp/secret"))
    assert frames.safe_fallback_category(unsafe) == frames.safe_warm_delta_reason(unsafe) == "unknown"
    assert frames.decision_telemetry_fields(fallback_category=unsafe, warm_delta_reason=unsafe) == {
        "fallback_category": "unknown", "warm_delta_reason": "unknown",
    }
    assert frames.decision_telemetry_fields(encoded_frame_bytes=98305) == {"encoded_frame_bytes": 98305}


def test_frame_invalid_clamp_blocks_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    policy = resolve_agy_policy_from_snapshot({
        "AGY_RESIDENT_FRAME_CLAMP_ENABLED": True, "frame_clamp_bytes": 1,
        "AGY_BRIDGE_DIAGNOSTICS_ENABLED": True,
    }, {})
    driver, base = AgyStreamJsonDriver(), PoolPolicy(frame_clamp_bytes=65536)
    ctx = TurnContext("demo", "", "hello", owner_hash="owner",
                      handler=SimpleNamespace(headers={"X-Subagent-Id": "sub-1"}))
    assert classify_eligibility(ctx, driver, base).eligible
    spawn = Mock(side_effect=AssertionError("unexpected spawn"))
    deps = PoolDeps(driver=driver, policy_fn=lambda: policy, transport_factory=spawn, source_home=tmp_path)
    pool = ResidentAgyPool("fake", ResidentHomeStore(tmp_path / "slots"), policy=base, deps=deps)
    acquire = Mock(side_effect=AssertionError("unexpected slot acquisition"))
    monkeypatch.setattr(pool, "_acquire_slot", acquire)
    caplog.set_level(logging.INFO, logger=ResidentAgyPool.__module__)
    assert pool.execute_if_eligible(ctx, None) is None
    acquire.assert_not_called()
    spawn.assert_not_called()
    assert pool._policy is base and base.frame_clamp_bytes == 65536
    (record,) = [r for r in caplog.records if r.name == ResidentAgyPool.__module__]
    assert vars(record)["fallback_category"] == "invalid_frame_policy"
    assert "encoded_frame_bytes" not in vars(record)


def _plan(prompt: str) -> ResidentDeliveryPlan:
    plan = plan_resident_delivery(prompt, AgyStreamJsonDriver().encode_turn, limits=LosslessLimits(),
                                  epoch=7, tool_emulation=False)
    assert plan is not None
    assert plan.total_prompt_bytes == len(prompt.encode()) == 240000
    assert (plan.chunk_count, len(plan.frames), plan.synthetic_count) == (3, 3, 2)
    assert plan.max_frame_bytes == max(map(len, plan.frames)) <= 90112
    texts = [json.loads(frame)["message"]["content"][0]["text"] for frame in plan.frames]
    for index, (text, mode) in enumerate(zip(texts, ("BUFFER_ONLY", "BUFFER_ONLY", "FINAL"), strict=True), 1):
        assert text.startswith(f"[BRIDGE_CHUNK {index}/3 {mode} ")
    assert "".join(map(unwrap_framed_chunk_text, texts)) == prompt
    return plan


@pytest.fixture(scope="module")
def plan() -> ResidentDeliveryPlan:
    return _plan("яabc" * 48000)


_ACK_1 = b'{"ack_id":"ack-1","event":"result","result":{"response":"ACK","usage":{"input_tokens":999,"output_tokens":777}}}\n'
_ACK_2 = _ACK_1.replace(b'"ack-1"', b'"ack-2"')
_DELTA = b'{"content":"private delta","reasoning":"private reasoning"}\n'
_FINAL = b'{"event":"result","result":{"response":"answer"}}\n'


def _ack_token(_: object, line: str) -> str:
    return json.loads(line).get("ack_id", "")


def _context(plan: ResidentDeliveryPlan, worker: Mock, sink: Mock) -> ChunkDeliveryContext:
    return ChunkDeliveryContext(
        driver=AgyStreamJsonDriver(), transport=worker, plan=plan, slot_epoch=7,
        owns_slot=lambda: True, cancel_fn=lambda: False, idle_s=5, deadline_s=10,
        clock=lambda: 0, on_final_line=sink,
        ack_token_fn=_ack_token, expected_ack_token_fn=lambda idx, _frame: f"ack-{idx + 1}")


def test_chunk_only_final_surfaces(plan: ResidentDeliveryPlan) -> None:
    worker, sink = Mock(spec=WorkerTransport), Mock(return_value=False)
    worker.iter_chunks.side_effect = [
        iter((_DELTA[:9], _DELTA[9:] + _ACK_1)), iter((_DELTA, _ACK_2)), iter((_FINAL,)),
    ]
    ctx = _context(plan, worker, sink)
    outcome = deliver_chunked_turn(ctx)
    assert outcome.ok and not outcome.retire_required
    assert (outcome.frames_written, outcome.acks_received) == (3, 2)
    assert [c.args[0] for c in worker.write_frame.call_args_list] == list(plan.frames)
    assert [c[0] for c in worker.method_calls] == ["write_frame", "iter_chunks"] * 3
    sink.assert_called_once_with(_FINAL.decode().strip())


def _assert_aborted(ctx: ChunkDeliveryContext, reason: str, *, acks: int = 0) -> None:
    outcome = deliver_chunked_turn(ctx)
    assert not outcome.ok and outcome.uncertain_write and outcome.retire_required
    assert outcome.abort_reason == reason
    assert (outcome.frames_written, outcome.acks_received) == (1, acks)
    assert isinstance(ctx.transport, Mock) and isinstance(ctx.on_final_line, Mock)
    (write,) = ctx.transport.write_frame.call_args_list
    assert write.args == (ctx.plan.frames[0],) and write.kwargs["timeout_s"] == ctx.idle_s
    assert write.kwargs["cancel_fn"]() is (reason in {"cancelled", "stale_epoch"})
    ctx.on_final_line.assert_not_called()


@pytest.mark.parametrize("response,reason,acks", [
    pytest.param(b'{"event":"result","is_error":true}\n', "ack_error", 0, id="ack_error"),
    pytest.param(_DELTA, "ack_error", 0, id="eof_before_ack"),
    pytest.param(b'{"step_update":{"step_type":"tool_use","name":"read_demo"}}\n' + _ACK_1,
                 "unexpected_tool", 0, id="unexpected_tool"),
    pytest.param(_ACK_1 + _FINAL, "unexpected_event", 1, id="data_after_ack"),
])
def test_ack_failure_no_replay(plan: ResidentDeliveryPlan, response: bytes, reason: str, acks: int) -> None:
    worker = Mock(spec=WorkerTransport)
    worker.iter_chunks.return_value = iter((response,))
    _assert_aborted(_context(plan, worker, Mock()), reason, acks=acks)


@pytest.mark.parametrize("reason", ["cancelled", "deadline_exceeded"])
def test_fallback_after_write_forbidden(plan: ResidentDeliveryPlan, reason: str) -> None:
    worker = Mock(spec=WorkerTransport)
    ctx = _context(plan, worker, Mock())
    if reason == "cancelled":
        ctx = replace(ctx, cancel_fn=lambda: worker.write_frame.called)
    else:
        ctx = replace(ctx, clock=lambda: ctx.deadline_s if worker.write_frame.called else 0)
    _assert_aborted(ctx, reason)


def test_epoch_lost_during_ack(plan: ResidentDeliveryPlan) -> None:
    worker = Mock(spec=WorkerTransport)
    worker.iter_chunks.return_value = iter((_ACK_1,))
    ctx = _context(plan, worker, Mock())
    _assert_aborted(replace(ctx, owns_slot=lambda: not worker.iter_chunks.called), "stale_epoch")


@pytest.mark.parametrize("enabled", [False, True])
def test_chunk_pool_usage(plan: ResidentDeliveryPlan, enabled: bool) -> None:
    policy = AgyTurnPolicy(pool_canonical_usage_enabled=enabled)
    stream = PoolTurnStream(TurnContext("demo", "", "hi"), None, Lock(), lambda: True, turn_policy=policy)
    worker = Mock(spec=WorkerTransport)
    usage = dict(input_tokens=20, output_tokens=5, cache_read_tokens=70, thinking_tokens=3)
    result = json.dumps({"event": "result", "result": {"response": "ok", "usage": usage}})
    worker.iter_chunks.side_effect = [iter((_ACK_1,)), iter((_ACK_2,)), iter(((result + "\n").encode(),))]
    ctx = _context(plan, worker, Mock())
    outcome = stream.read_chunked(replace(ctx, on_final_line=lambda line: stream._consume_line(ctx.driver, line)))
    assert outcome.ok and outcome.acks_received == 2
    turn = stream.finish()
    assert turn.text == "ok" and not turn.err
    canonical = turn_usage_of(turn)
    if not enabled:
        assert canonical is None and turn.usage == Usage(20, 5, 70, None)
        return
    assert canonical is not None and turn.usage == Usage(90, 8, 70, None)
    assert build_turn_wire_usage(canonical) == {
        "prompt_tokens": 90, "completion_tokens": 8, "total_tokens": 98,
        "prompt_tokens_details": {"cached_tokens": 70},
        "completion_tokens_details": {"reasoning_tokens": 3},
    }


@pytest.mark.parametrize("chunking,canonical", [(False, False), (True, False), (False, True)],
                         ids=["legacy", "chunking", "canonical_usage"])
def test_chunk_pool_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunking: bool, canonical: bool,
) -> None:
    policy = AgyTurnPolicy(resident_chunking_enabled=chunking, pool_canonical_usage_enabled=canonical)
    prompt = "x" * 240000 if chunking else "hello"
    ctx = TurnContext("demo", "", prompt, owner_hash="owner",
                      handler=SimpleNamespace(headers={"X-Subagent-Id": "sub-1"}))
    home = Mock(spec=ResidentHomeStore)
    home.prepare_slot_home.return_value = tmp_path
    worker = Mock(spec=WorkerTransport, pgid=123)
    worker.terminate_group.return_value = True
    usage = dict(input_tokens=20, output_tokens=5, cache_read_tokens=70, thinking_tokens=3)
    result = json.dumps({"event": "result", "result": {"response": "ok", "usage": usage}})
    worker.iter_chunks.return_value = iter(((result + "\n").encode(),))
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, env: env)
    deps = PoolDeps(transport_factory=lambda *_: worker, source_home=tmp_path, policy_fn=lambda: policy,
                    free_mem_fn=lambda: 80, total_mem_fn=lambda: 65536, reasoning_policy_eval=lambda: False)
    pool = ResidentAgyPool("fake", home, deps=deps)
    try:
        turn = pool.execute_if_eligible(ctx, None)
        if chunking:
            assert not getattr(pool._driver, "supports_correlated_chunk_ack", False)
            assert turn is None and worker.write_frame.call_count == worker.iter_chunks.call_count == 0
            return
        assert worker.write_frame.call_count == 1
        assert turn is not None and turn.text == "ok" and not turn.err
        if canonical:
            sidecar = turn_usage_of(turn)
            assert sidecar is not None, turn.usage
            assert build_turn_wire_usage(sidecar)["total_tokens"] == 98
        else:
            assert turn_usage_of(turn) is None and turn.usage == Usage(20, 5, 70, None)
    finally:
        pool.set_enabled(False)


def _probe_input() -> tuple[ResidentDeliveryPlan, str]:
    # Каждый кадр содержит только свою часть случайного маркера.
    first, middle, last = (secrets.token_hex(6) for _ in range(3))
    head = f"Part A = {first}\n"
    body = f"\nPart B = {middle}\n"
    tail = (f"\nPart C = {last}\nDo not use tools. Reply only with the values of parts "
            "A, B and C in order, joined by hyphens. Ignore padding.")
    prompt = head.ljust(120000, "x") + body
    return _plan(prompt.ljust(240000 - len(tail), "y") + tail), f"{first}-{middle}-{last}"


@pytest.mark.skipif(os.environ.get("AGY_ISOLATED_PROBE") != "1",
                    reason="isolated agy.real 1.6.4 probe requires AGY_ISOLATED_PROBE=1")
def test_cli_164_lossless(tmp_path: Path) -> None:
    binary = shutil.which("agy.real")
    if not binary:
        pytest.fail("agy.real 1.6.4 is missing from PATH")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = {**xdg_env(home), "PATH": os.defpath, "TMPDIR": str(tmp_path)}
    limits = resolve_lossless_limits(os.environ)
    driver = AgyStreamJsonDriver()
    plan, marker = _probe_input()
    idle = limits.final_turn_idle_timeout_s
    total = plan.synthetic_count * limits.chunk_ack_timeout_s + idle
    try:
        version = subprocess.run([binary, "--version"], env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=limits.chunk_ack_timeout_s)
        if version.returncode or version.stdout.strip() != b"1.6.4":
            pytest.fail("expected exact agy.real version 1.6.4")
        argv = driver.build_argv([binary], {"print_timeout_s": total})
        worker = SubprocessWorkerTransport(argv, env, str(tmp_path))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        pytest.fail(f"isolated agy.real startup failed ({type(exc).__name__})")
    try:
        stream = PoolTurnStream(TurnContext("demo", "", ""), None, Lock(), lambda: True)
        outcome = deliver_chunked_turn(ChunkDeliveryContext(
            driver=driver, transport=worker, plan=plan, slot_epoch=7, owns_slot=lambda: True,
            cancel_fn=lambda: False, idle_s=idle, deadline_s=time.monotonic() + total, clock=time.monotonic,
            ack_token_fn=_ack_token, expected_ack_token_fn=lambda idx, _frame: f"ack-{idx + 1}",
            on_final_line=lambda line: stream._consume_line(driver, line)))
        if not outcome.ok or (outcome.frames_written, outcome.acks_received) != (3, 2):
            pytest.fail(f"isolated chunk/ACK delivery failed ({outcome.abort_reason})")
        answer = stream.finish()
        if answer.err or answer.text.strip() != marker:
            pytest.fail("isolated final answer did not preserve the three-part marker")
    finally:
        if not worker.terminate_group(limits.kill_grace_s):
            pytest.fail("isolated agy.real process group did not terminate")
