"""Регрессии второго цикла для разбора, корреляции и доставки кадров AGY."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from adapters import agy_live_bridge as live
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_runtime import AgyRuntime
from adapters.agy_turn_delivery import _Delivery
from adapters.stdio_drivers import agy_pool_delivery as delivery, agy_stream_driver as pool_driver
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_session import PoolFrame, PoolTurnStream
from adapters.stdio_drivers.agy_stream_transport import WorkerTransport
from core import agy_resident_chunking as chunks, tool_emulation as tools
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, MIN_FRAME_BYTES, LosslessLimits
from core.lossless_turn_delivery import AckAction, SyntheticAckGate
from core.request_id import current_request_id
from core.tool_envelope_reconstruct import _has_structural_tag, reconstruct_tool_call
from core.tool_post_call_policy import PostCallPolicy

_CALL = {"name": "read_demo", "arguments": {"path": "a"}}
_REPAIR = {"json_repair_enabled": True, "envelope_reconstruct_enabled": True}
_FINAL = b'{"event":"result","result":"ok"}\n'
_LIMIT = MIN_FRAME_BYTES


@pytest.fixture(autouse=True)
def _isolate_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "get_default_flag_store", Mock(return_value=Mock(current=lambda: None)))
    monkeypatch.setattr(tools._avw, "is_tool_contract_v2_enabled", lambda: False)
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "a" * 40)
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "off")


@pytest.mark.parametrize("tag", ["<tool_call>", "</tool_call>", "</tool>"])
def test_structural_tags_only_outside_json_strings(tag: str) -> None:
    literal = json.dumps({"name": "read_demo", "arguments": {"path": f'a"\\{tag}'}})
    malformed = literal + tag
    assert _has_structural_tag(tag)
    assert not _has_structural_tag(literal)
    assert _has_structural_tag(malformed)
    result = reconstruct_tool_call(malformed, enabled=True, json_repair_enabled=True)
    assert (result.outcome, result.reason, result.call) == ("reject", "wrong_close_tag", None)


def test_v2_preserves_call_order_with_reconstruction() -> None:
    calls = [_CALL, {"name": "read_demo", "arguments": {"path": "b"}}]
    inner = "<tool_call>".join(map(json.dumps, calls))
    with patch.object(tools._avw, "parse_tool_blocks_if_v2", return_value=(True, calls)) as parse:
        legacy = tools._parse_tool_call_blocks(inner, v2_enabled=True, json_repair_enabled=True)
        enabled = tools._parse_tool_call_blocks(inner, v2_enabled=True, **_REPAIR)
    assert legacy == enabled == calls
    assert parse.call_count == 2
    parse.assert_called_with(inner, open_tag="<tool_call>", v2_enabled=True)


def test_wrong_close_without_v2_publishes_no_calls() -> None:
    inner = json.dumps(_CALL) + "</tool>"
    assert tools._parse_tool_call_blocks(inner, v2_enabled=False, **_REPAIR) is None
    publish = Mock()
    stream = tools.StreamNormalizer(on_tool_call=publish)
    stream.configure_post_call_policy(PostCallPolicy(**_REPAIR))
    with pytest.raises(tools.LiveParserError, match="malformed tool_call block"):
        stream.feed(f"<tool_call>{inner}</tool_call>")
        stream.finish()
    publish.assert_not_called()
    assert stream.tool_calls == []


@pytest.mark.parametrize("rid", ["", "explicit-1"])
def test_cold_invalidation_correlates_with_pinned_request(rid: str, caplog: pytest.LogCaptureFixture) -> None:
    ctx = TurnContext("demo", "", "hi", emulate_tools=True, **({"rid": rid} if rid else {}))
    policy = AgyTurnPolicy(generation=7, diagnostics_enabled=True)
    runtime = AgyRuntime(Mock(), Mock(), resume=Mock())
    token = current_request_id.set("r1")
    try:
        with caplog.at_level(logging.INFO, logger=live.__name__):
            turn = _Delivery(Mock(ctx=ctx), AgyConfigSnapshot(2, Path("unused.json"), None),
                             None, None, turn_policy=policy)
            _ = current_request_id.set("r2")
            lines = iter(['{"event":"result","result":"<tool_call>bad</tool_call>"}'])
            result = runtime._consume(turn, SyntheticAckGate(0), lines)
    finally:
        current_request_id.reset(token)
    assert (result.state, result.error_kind) == ("live_invalidated", "malformed_tool_call")
    receipt, outcome = [vars(r) for r in caplog.records if r.name == live.__name__]
    assert receipt["msg"].startswith("agy_effective_policy ")
    assert outcome["msg"].startswith("agy_turn_outcome_correlation ")
    assert receipt["req_id"] == outcome["req_id"] == (rid or "r1")
    assert receipt["receipt"]["generation"] == outcome["generation"] == policy.generation


class _AdvertisedAckDriver(AgyStreamJsonDriver):
    supports_correlated_chunk_ack = True


class _CorrelatedAckDriver(_AdvertisedAckDriver):
    @staticmethod
    def expected_chunk_ack_token(index: int, _frame: bytes) -> str:
        return f"ack-{index}"

    @staticmethod
    def extract_chunk_ack_token(_chunk: object, line: str) -> str:
        return str(json.loads(line)["ack_id"])


def _worker(synthetic_count: int) -> Mock:
    worker = Mock(spec=WorkerTransport, pgid=123)
    worker.terminate_group.return_value = worker.alive.return_value = True
    worker.rss_mb.return_value = 1
    replies = [
        iter([json.dumps({"event": "result", "result": "ACK", "ack_id": f"ack-{index}"}).encode() + b"\n"])
        for index in range(synthetic_count)
    ]
    worker.iter_chunks.side_effect = [*replies, iter([_FINAL])]
    return worker


def _read_context(ctx: TurnContext, worker: WorkerTransport, limit: int) -> delivery.PoolReadContext:
    return delivery.PoolReadContext(
        ctx, worker, 3, lambda: True, lambda: 0.0, 5.0, None, lambda _ctx, _ttl: 10.0,
        max_frame_bytes=limit,
    )


def test_chunk_delivery_requires_both_ack_callbacks() -> None:
    ctx = TurnContext("demo", "", "x " * _LIMIT)
    policy = PoolPolicy(frame_clamp_bytes=_LIMIT)
    turn_policy = AgyTurnPolicy(resident_chunking_enabled=True)
    incomplete, complete = _AdvertisedAckDriver(), _CorrelatedAckDriver()
    with patch.object(delivery, "resolve_lossless_limits", return_value=LosslessLimits()):
        assert delivery.maybe_plan_cold_chunking(ctx, incomplete, policy, turn_policy) is None
        plan = delivery.maybe_plan_cold_chunking(ctx, complete, policy, turn_policy)
    assert plan is not None and len(plan.frames) >= 2
    worker = _worker(plan.synthetic_count)
    read = _read_context(ctx, worker, _LIMIT)
    stream = PoolTurnStream(ctx, None, Lock(), read.owns_slot)
    rejected, clean_ok = delivery.read_pool_turn(stream, incomplete, plan, read, None)
    assert not clean_ok and rejected.err == "ack_correlation_unavailable"
    worker.write_frame.assert_not_called()
    worker.iter_chunks.assert_not_called()
    stream = PoolTurnStream(ctx, None, Lock(), read.owns_slot)
    result, clean_ok = delivery.read_pool_turn(stream, complete, plan, read, None)
    assert clean_ok and result.text == "ok"
    assert [call.args[0] for call in worker.write_frame.call_args_list] == list(plan.frames)


def test_terminal_ack_must_match_expected_token() -> None:
    state = chunks.ResidentChunkState(SyntheticAckGate(1), slot_epoch=3)
    leased, ok = chunks.lease_delivery(state, 3)
    assert ok
    writing, ok = chunks.start_frame_write(leased, is_final=False, expected_ack_token="tok-A")
    assert ok
    foreign = chunks.ChunkEventInput(True, False, 3, ack_token="tok-B")
    aborted, action = chunks.classify_chunk_event(writing, foreign)
    assert action is AckAction.ACK_ERROR and aborted.abort_reason == chunks.AbortReason.ACK_ERROR
    assert aborted.state is chunks.ResidentDeliveryState.ABORTED and aborted.acks_received == 0
    expected = chunks.ChunkEventInput(True, False, 3, ack_token="tok-A")
    ready, action = chunks.classify_chunk_event(writing, expected)
    assert action is AckAction.ACK_CONSUMED and ready.state is chunks.ResidentDeliveryState.LEASED
    assert (ready.acks_received, ready.gate.pending_acks, ready.expected_ack_token) == (1, 0, "")
    duplicate, action = chunks.classify_chunk_event(ready, expected)
    assert action is AckAction.ACK_ERROR and duplicate.acks_received == 1


@pytest.fixture(params=[False, True], ids=["oversize-synthetic", "oversize-final"])
def oversized_plan(request: pytest.FixtureRequest) -> chunks.ResidentDeliveryPlan:
    large = b"x" * (_LIMIT + 1)
    frames = (b"other", large) if request.param else (large, b"other")
    return chunks.ResidentDeliveryPlan(frames, 1, 2, _LIMIT + 1, len(large), HARD_FRAME_CLAMP_BYTES)


def test_read_pool_rejects_oversize_before_writes(oversized_plan: chunks.ResidentDeliveryPlan) -> None:
    ctx, worker = TurnContext("demo", "", "hi"), _worker(1)
    read = _read_context(ctx, worker, _LIMIT)
    stream = PoolTurnStream(ctx, None, Lock(), read.owns_slot)
    result, clean_ok = delivery.read_pool_turn(stream, _CorrelatedAckDriver(), oversized_plan, read, None)
    assert not clean_ok and result.err == "unexpected_event"
    worker.write_frame.assert_not_called()


def _pool(tmp_path: Path, worker: Mock, turn_policy: AgyTurnPolicy) -> pool_driver.ResidentAgyPool:
    home = Mock()
    home.prepare_slot_home.return_value = tmp_path
    deps = pool_driver.PoolDeps(
        driver=_CorrelatedAckDriver(), transport_factory=lambda *_: worker, source_home=tmp_path,
        clock=lambda: 0.0, free_mem_fn=lambda: 80, total_mem_fn=lambda: 65536,
        reasoning_policy_eval=Mock(return_value=False), policy_fn=lambda: turn_policy,
    )
    return pool_driver.ResidentAgyPool("fake", home, deps=deps)


def _eligible_turn(prompt: str) -> TurnContext:
    return TurnContext("demo", "", prompt, owner_hash="owner", handler=SimpleNamespace(headers={"X-Subagent-Id": "sub"}))


def test_pool_forwards_turn_frame_limit(
    oversized_plan: chunks.ResidentDeliveryPlan, tmp_path: Path,
) -> None:
    worker = _worker(1)
    policy = AgyTurnPolicy(resident_frame_clamp_enabled=True, frame_clamp_bytes=_LIMIT,
                           resident_chunking_enabled=True)
    pool = _pool(tmp_path, worker, policy)
    with (patch.object(pool_driver, "maybe_plan_cold_chunking", return_value=oversized_plan) as build_plan,
          patch.object(AgyStreamJsonDriver, "build_env", return_value={})):
        result = pool.execute_if_eligible(_eligible_turn("x" * _LIMIT), None)
    assert build_plan.call_count == 1
    assert result is not None and result.err == "unexpected_event"
    worker.write_frame.assert_not_called()


@pytest.mark.parametrize("warm", [False, True], ids=["slot-unavailable", "reap-unconfirmed"])
def test_slot_refusal_preserves_encoded_size(warm: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    worker = _worker(0)
    pool = _pool(tmp_path, worker, AgyTurnPolicy(diagnostics_enabled=True))
    ctx = _eligible_turn("привет")
    with patch.object(AgyStreamJsonDriver, "build_env", return_value={}):
        if warm:
            result = pool.execute_if_eligible(ctx, None)
            assert result is not None and result.state == "done"
    size = len(AgyStreamJsonDriver().encode_turn(ctx.prompt))
    delta = PoolFrame("delta_frame_oversize", delta_len=len(ctx.prompt), encoded_frame_bytes=size)
    with (patch.object(pool_driver, "warm_frame", return_value=delta),
          patch.object(pool, "_retire", return_value=False),
          patch.object(pool, "_admit_new", return_value=None),
          caplog.at_level(logging.INFO, logger=pool_driver.__name__)):
        assert pool.execute_if_eligible(ctx, None) is None
    (decision,) = [vars(r) for r in caplog.records if r.msg == "agy_resident_frame_decision %s"]
    assert decision["encoded_frame_bytes"] == size
