"""R10f. Регрессии первого цикла для парсера, снимка хода и резидентной доставки."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from adapters import agy_live_bridge as live, agy_runtime as runtime
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_turn_delivery import _Delivery
from adapters.stdio_drivers import agy_pool_session
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_frame_policy import resolve_effective_threshold
from adapters.stdio_drivers.agy_pool_delivery import ChunkDeliveryContext, deliver_chunked_turn
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from adapters.stdio_drivers.agy_stream_transport import WorkerTransport
from core import agy_resident_chunking as chunks, tool_emulation as tools
from core.agy_resident_chunking import ChunkEventInput, ResidentChunkState, ResidentDeliveryState as State
from core.agy_resume_plan import DeltaDecision
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext
from core.lossless_contracts import LosslessLimits
from core.lossless_turn_delivery import AckAction, SyntheticAckGate
from core.request_id import current_request_id
from core.tool_envelope_reconstruct import reconstruct_tool_call
from core.tool_post_call_policy import PostCallPolicy

_SCHEMA = {"read_demo": {"type": "object", "properties": {"path": {"type": "string"}},
                         "required": ["path"], "additionalProperties": False}}
_REPAIR = dict(envelope_reconstruct_enabled=True, json_repair_enabled=True)
_FRACTURED = '{"path":"</tool>"},"name":"read_demo"}'
_WRONG = '{"name":"read_demo","arguments":{"path":"a"}}</tool>'
_FINAL = b'{"event":"result","result":"ok"}\n'

@pytest.fixture(autouse=True)
def _isolated_flags(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=live.__name__)
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "a" * 40)  # Диагностика без git.
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "off")
    monkeypatch.setattr(tools._avw, "is_tool_contract_v2_enabled", lambda: False)
    store = Mock(current=Mock(return_value=None))
    monkeypatch.setattr(live, "get_default_flag_store", lambda: store)  # Без фонового потока.

@pytest.mark.parametrize("tag,fractured", [("</tool>", False), ("<tool_call>", False),
                                           ("</tool_call>", False), ("</tool>", True)])
def test_literal_tags_inside_arguments(tag: str, fractured: bool) -> None:
    expected = {"name": "read_demo", "arguments": {"path": tag}}
    raw = _FRACTURED if fractured else json.dumps(expected)
    result = reconstruct_tool_call(raw, _SCHEMA, enabled=True, json_repair_enabled=True)
    assert result.outcome == ("accept" if fractured else "not_applicable")
    assert result.call == (expected if fractured else None)
    assert tools._parse_tool_call_block(raw, _SCHEMA, v2_enabled=False, **_REPAIR) == expected
    published: list[object] = []
    stream = tools.StreamNormalizer(on_tool_call=published.append, tool_schemas=_SCHEMA)
    stream.configure_post_call_policy(PostCallPolicy(**_REPAIR))
    stream.feed(f"<tool_call>{raw}</tool_call>")
    stream.finish()
    assert published == stream.tool_calls == [expected]

@pytest.mark.parametrize("suffix", ["", '<tool_call>{"name":"read_demo","arguments":{"path":"b"}}'])
def test_wrong_close_is_terminal(suffix: str) -> None:
    raw = _WRONG + suffix
    result = reconstruct_tool_call(raw, _SCHEMA, enabled=True, json_repair_enabled=True)
    assert (result.outcome, result.reason, result.call) == ("reject", "wrong_close_tag", None)
    sink = Mock()
    stream = tools.StreamNormalizer(on_tool_call=sink, tool_schemas=_SCHEMA)
    stream.configure_post_call_policy(PostCallPolicy(**_REPAIR))
    with patch.object(tools, "_split_tool_call_inner") as split, patch.object(tools, "_loads_tolerant") as load:
        assert tools._parse_tool_call_block(raw, _SCHEMA, v2_enabled=False, **_REPAIR) is None
        assert tools._parse_tool_call_blocks(raw, _SCHEMA, v2_enabled=False, **_REPAIR) is None
        with pytest.raises(tools.LiveParserError, match="malformed tool_call block"):
            stream.feed(f"<tool_call>{raw}</tool_call>")
            stream.finish()
        split.assert_not_called()
        load.assert_not_called()
    sink.assert_not_called()
    assert stream.tool_calls == []

def test_v2_unhandled_does_not_reconstruct() -> None:
    raw = '{"path":"a"},"name":"read_demo"}'
    with patch.object(tools._avw, "parse_tool_block_if_v2", return_value=(False, None)) as parse:
        assert tools._parse_tool_call_block(raw, _SCHEMA, v2_enabled=True, **_REPAIR) is None
        parse.assert_called_once_with(raw, v2_enabled=True)
    with patch.object(tools._avw, "parse_tool_blocks_if_v2", return_value=(False, None)) as parse:
        expected = {"name": "read_demo", "arguments": {"path": "a"}}
        assert tools._parse_tool_call_blocks(raw, _SCHEMA, v2_enabled=True, **_REPAIR) == [expected]
        parse.assert_called_once_with(raw, open_tag=tools.TOOL_CALL_OPEN, v2_enabled=True)
        assert tools._parse_tool_call_blocks(_WRONG, _SCHEMA, v2_enabled=True, **_REPAIR) is None

@pytest.mark.parametrize("emulate", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_no_flags_policy_matches_receipt(emulate: bool, enabled: bool, caplog: pytest.LogCaptureFixture) -> None:
    policy = AgyTurnPolicy(envelope_reconstruct_enabled=enabled, diagnostics_enabled=True)
    cls = live.LiveToolStreamBridge
    with patch.object(cls, "from_policy", wraps=cls.from_policy) as build:
        bridge = live.build_agy_live_bridge(emulate_tools=emulate, sse_writer=None, flag_store=None, turn_policy=policy)
    (record,) = [r for r in caplog.records if r.name == live.__name__]
    assert vars(record)["receipt"]["E"] is enabled
    assert build.call_args.kwargs["post_call_policy"].envelope_reconstruct_enabled is enabled
    if emulate:
        assert bridge._normalizer._post_call_policy.envelope_reconstruct_enabled is enabled

@pytest.mark.parametrize("req_id", ["", "explicit-id"])
@pytest.mark.parametrize("diagnostics", [False, True])
def test_request_correlation(req_id: str, diagnostics: bool, caplog: pytest.LogCaptureFixture) -> None:
    policy = AgyTurnPolicy(diagnostics_enabled=diagnostics)
    explicit = {"req_id": req_id} if req_id else {}
    token = current_request_id.set("context-id")
    try:
        live.build_agy_live_bridge(emulate_tools=False, sse_writer=None, turn_policy=policy, **explicit)
        live.format_cold_live_invalidated_err(ValueError("bad"), policy=policy, **explicit)
    finally:
        current_request_id.reset(token)
    records = [vars(r) for r in caplog.records if r.name == live.__name__]
    if not diagnostics:
        assert records == []
        return
    receipt, error = records
    assert receipt["receipt"]["event"] == "snapshot" and error["outcome"] == "live_invalidated"
    assert receipt["req_id"] == error["req_id"] == (req_id or "context-id")

@pytest.mark.parametrize("invalid", [False, True])
def test_consume_pinned_policy(invalid: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "agy.json"
    path.write_text('{"AGY_BRIDGE_DIAGNOSTICS_ENABLED":true}')
    policy = live.load_live_turn_policy(env={"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(path)}, generation=1)
    ctx = TurnContext("demo", "", "hi", emulate_tools=True)
    rt = runtime.AgyRuntime(Mock(), Mock(), resume=Mock())
    delivery = _Delivery(Mock(ctx=ctx), AgyConfigSnapshot(2, path, None), None, None, turn_policy=policy)
    assert delivery.stream.turn_policy is policy and policy.diagnostics_enabled
    path.write_text('{"AGY_BRIDGE_DIAGNOSTICS_ENABLED":false}')
    caplog.clear()
    text = "<tool_call>bad</tool_call>" if invalid else "ok"
    lines = iter([json.dumps({"event": "result", "result": text})])
    with (patch.object(runtime, "load_agy_turn_policy") as load, patch("builtins.open") as builtin,
          patch("core.agy_flag_config.load_agy_turn_policy") as core_load,
          patch("io.open") as io_open, patch("os.open") as os_open,
          patch.object(runtime, "format_cold_live_invalidated_err", wraps=live.format_cold_live_invalidated_err) as fmt):
        turn = rt._consume(delivery, SyntheticAckGate(0), lines)
        for reader in (load, core_load, builtin, io_open, os_open):
            reader.assert_not_called()
    if invalid:
        assert (turn.state, turn.error_kind) == ("live_invalidated", "malformed_tool_call")
        assert fmt.call_args.kwargs["policy"] is policy
        assert [vars(r)["generation"] for r in caplog.records if r.name == live.__name__] == [1]
    else:
        fmt.assert_not_called()
        assert turn.state == "done" and turn.text == "ok"

@pytest.mark.parametrize("clamp,expected", [(None, 65536), (90000, 65536), (32768, 32768)])
def test_base_limit(clamp: int | None, expected: int) -> None:
    assert resolve_effective_threshold(clamp, base_limit=65536) == (expected, True, None)
    limits = chunks.DeliveryPlanOptions(clamp).effective_limits(LosslessLimits(hard_frame_clamp_bytes=65536))
    assert limits.safe_frame_bytes == limits.hard_frame_clamp_bytes == expected

def _wire_size(text: str) -> int:
    message = {"role": "user", "content": [{"type": "text", "text": text}]}
    wire = json.dumps({"type": "user", "event": "user", "message": message}, ensure_ascii=False, separators=(",", ":"))
    return len((wire + "\n").encode())

def test_frame_bytes_per_attempt(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    home, worker = Mock(), Mock(spec=WorkerTransport, pgid=123)
    home.prepare_slot_home.return_value = tmp_path
    worker.terminate_group.return_value = worker.alive.return_value = True
    worker.rss_mb.return_value = 1
    worker.iter_chunks.side_effect = [iter([_FINAL]), iter([_FINAL])]
    deps = PoolDeps(clock=lambda: 0, transport_factory=lambda *_: worker, source_home=tmp_path, reasoning_policy_eval=lambda: False,
                    free_mem_fn=lambda: 80, total_mem_fn=lambda: 65536, policy_fn=lambda: AgyTurnPolicy(diagnostics_enabled=True))
    pool = ResidentAgyPool("fake", home, deps=deps)
    large, delta, cold = 'я"\n' * 20000, "€" * 34000, "новый\n"
    ctx = TurnContext("demo", "", large, owner_hash="owner", handler=SimpleNamespace(headers={"X-Subagent-Id": "sub"}))
    try:
        with patch.object(AgyStreamJsonDriver, "build_env", return_value={}):
            assert pool.execute_if_eligible(ctx, None) is None
            worker.write_frame.assert_not_called()
            first = pool.execute_if_eligible(replace(ctx, prompt="hi"), None)
            assert first is not None and first.text == "ok"
            # Обычная дельта — суффикс промпта. Задаём независимо размеры двух попыток.
            with patch.object(agy_pool_session, "select_delta", return_value=DeltaDecision(delta, "resumed")):
                second = pool.execute_if_eligible(replace(ctx, prompt=cold), None)
            assert second is not None and second.text == "ok" and worker.write_frame.call_count == 2
            assert "action=retire_respawn reason=delta_frame_oversize" in caplog.text
    finally:
        pool.set_enabled(False)
    decisions = [vars(r) for r in caplog.records if r.getMessage().startswith("agy_resident_frame_decision ")]
    assert [(r.get("fallback_category"), r["encoded_frame_bytes"]) for r in decisions] == [
        ("frame_oversize", _wire_size(large)), (None, _wire_size("hi")),
        ("delta_frame_oversize", _wire_size(delta)), (None, _wire_size(cold))]
    assert decisions[2]["warm_delta_reason"] == "delta_frame_oversize" and "warm_delta_reason" not in decisions[3]

def _stable[T](state: ResidentChunkState, transition: Callable[[ResidentChunkState], T]) -> T:
    before = deepcopy(state)
    result = transition(state)
    assert state == before and state.gate == before.gate
    assert transition(state) == result and state == before
    return result

def test_immutable_delivery_and_terminal_commit() -> None:
    state = ResidentChunkState(SyntheticAckGate(1), 7)
    with pytest.raises(FrozenInstanceError):
        setattr(state, "slot_epoch", 8)
    leased, ok = _stable(state, lambda s: chunks.lease_delivery(s, 7))
    assert ok and leased.state is State.LEASED
    writing, ok = _stable(leased, lambda s: chunks.start_frame_write(s, is_final=False, expected_ack_token="one"))
    assert ok and writing.state is State.WRITE_CHUNK
    ack = ChunkEventInput(True, False, 7, ack_token="one")
    ready, action = _stable(writing, lambda s: chunks.classify_chunk_event(s, ack))
    assert action is AckAction.ACK_CONSUMED and ready.gate.pending_acks == 0
    final, ok = _stable(ready, lambda s: chunks.start_frame_write(s, is_final=True))
    assert ok and final.state is State.WRITE_FINAL
    streaming, action = _stable(final, lambda s: chunks.classify_chunk_event(s, ChunkEventInput(False, False, 7)))
    assert action is AckAction.SURFACE and streaming.state is State.STREAM_FINAL
    assert _stable(streaming, lambda s: chunks.commit_delivery(s, epoch=7)) == (streaming, False)
    eof = _stable(streaming, lambda s: chunks.abort_delivery(s, "final_error"))
    failed, _ = _stable(streaming, lambda s: chunks.classify_chunk_event(s, ChunkEventInput(True, True, 7)))
    for aborted in (eof, failed):
        assert aborted.state is State.ABORTED and chunks.commit_delivery(aborted, epoch=7) == (aborted, False)
    terminal, action = _stable(streaming, lambda s: chunks.classify_chunk_event(s, ChunkEventInput(True, False, 7)))
    assert action is AckAction.SURFACE and terminal.state is State.FINAL_TERMINAL
    committed, ok = _stable(terminal, lambda s: chunks.commit_delivery(s, epoch=7))
    assert ok and committed.state is State.COMMITTED

def _context(worker: Mock, sink: Mock, *frames: bytes) -> ChunkDeliveryContext:
    count = len(frames)
    plan = chunks.ResidentDeliveryPlan(frames, count - 1, count, sum(map(len, frames)), max(map(len, frames)), 98304)
    return ChunkDeliveryContext(AgyStreamJsonDriver(), worker, plan, 7, lambda: True, lambda: False,
                                5, 10, lambda: 0, sink, ack_token_fn=lambda _, line: json.loads(line).get("ack_id", ""),
                                expected_ack_token_fn=lambda idx, _frame: f"ack-{idx + 1}")

@pytest.mark.parametrize("tail", [b'{"more":true}\n', b'{"more":', b"\xe2\x82", b" \n\t "])
def test_final_tail(tail: bytes) -> None:
    worker, sink = Mock(spec=WorkerTransport), Mock(return_value=True)
    worker.iter_chunks.return_value = iter([_FINAL + tail])
    outcome = deliver_chunked_turn(_context(worker, sink, b"final"))
    assert outcome.ok is (not tail.strip()) and outcome.retire_required is bool(tail.strip())
    assert outcome.abort_reason == ("unexpected_event" if tail.strip() else "")
    sink.assert_called_once_with(_FINAL.decode().strip())

@pytest.mark.parametrize("line", [b'{"content":"delta"}\n', b'{"event":"result","is_error":true}\n'])
def test_eof_or_failed_terminal(line: bytes) -> None:
    worker, sink = Mock(spec=WorkerTransport), Mock(return_value=True)
    worker.iter_chunks.return_value = iter([line])
    outcome = deliver_chunked_turn(_context(worker, sink, b"final"))
    assert not outcome.ok and outcome.retire_required and outcome.abort_reason == "final_error"
    sink.assert_called_once_with(line.decode().strip())

def test_revoked_during_write() -> None:
    worker, sink, owned = Mock(spec=WorkerTransport), Mock(), Mock(return_value=True)
    ctx = replace(_context(worker, sink, b"a", b"b"), owns_slot=owned)
    cancelled: list[bool] = []

    def write(frame: bytes, *, timeout_s: float, cancel_fn: Callable[[], bool]) -> None:
        assert not cancel_fn()
        owned.return_value = False
        cancelled.append(cancel_fn())
        if cancelled[-1]:
            raise InterruptedError

    worker.write_frame.side_effect = write
    outcome = deliver_chunked_turn(ctx)
    assert not outcome.ok and outcome.retire_required and outcome.abort_reason == "stale_epoch"
    assert cancelled == [True] and worker.write_frame.call_count == outcome.frames_written == 1
    worker.iter_chunks.assert_not_called()
    sink.assert_not_called()

@pytest.mark.parametrize("mode", ["same_id", "missing_id", "identical_line"])
def test_second_ack_replay(mode: str) -> None:
    worker, sink = Mock(spec=WorkerTransport), Mock()
    ctx = _context(worker, sink, b"a", b"b", b"final")
    assert ctx.require_ack_correlation
    first = b'{"event":"result","ack_id":"ack-1","result":"ACK"}\n'
    second = first.replace(b'"ack_id":"ack-1",', b"")
    if mode == "same_id":
        second = first.replace(b"{", b'{"index":2,')
    elif mode == "identical_line":
        ctx = replace(ctx, require_ack_correlation=False, ack_token_fn=None, expected_ack_token_fn=None)
        first = second
    worker.iter_chunks.side_effect = [iter([first]), iter([second]), iter([_FINAL])]
    outcome = deliver_chunked_turn(ctx)
    assert not outcome.ok and outcome.retire_required and outcome.abort_reason == "ack_error"
    assert (outcome.frames_written, outcome.acks_received) == (2, 1)
    assert [c.args[0] for c in worker.write_frame.call_args_list] == [b"a", b"b"]
    sink.assert_not_called()

@pytest.mark.parametrize("bad,limit", [(b"", 32), (b"x" * 33, 32), pytest.param(b"x" * 98305, 99999, id="hard")])
@pytest.mark.parametrize("last", [False, True])
def test_invalid_plan_before_any_write(bad: bytes, limit: int, last: bool) -> None:
    worker = Mock(spec=WorkerTransport)
    frames = (b"a", bad) if last else (bad, b"final")
    outcome = deliver_chunked_turn(replace(_context(worker, Mock(), *frames), max_frame_bytes=limit))
    assert not outcome.ok and not outcome.uncertain_write and outcome.frames_written == 0
    worker.write_frame.assert_not_called()
