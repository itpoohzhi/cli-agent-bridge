"""Regression contracts for multi-turn lossless delivery and protocol hygiene."""
from __future__ import annotations

import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge"))

from agy_runtime.effort_capability import effort_cli_args  # noqa: E402
from agy_runtime.worker_rotation_policy import (  # noqa: E402
    ReuseProbe, SlotBinding, SlotReuseVerdict, decide_slot_reuse,
)
from core.ack_chunk_filter import AckChunkReasoningFilter  # noqa: E402
from core.tool_post_call_policy import (  # noqa: E402
    PostCallContext, PostCallEvent, PostCallFSM, PostCallState,
)


@pytest.mark.parametrize("calls", [0, 1])
def test_orphan_reasoning_is_benign(calls: int) -> None:
    ctx = PostCallContext(True, True, False, False, calls)
    decision = PostCallFSM.decide(PostCallState.ACTIVE, PostCallEvent.ORPHAN_REASONING_CLOSE, ctx)
    assert not decision.raise_parse_error
    assert decision.drop_silently == bool(calls)


def test_orphan_tool_before_valid_call_fails_closed() -> None:
    ctx = PostCallContext(True, True, False, False, 0)
    assert PostCallFSM.decide(PostCallState.ACTIVE, PostCallEvent.ORPHAN_TOOL_CLOSE, ctx).raise_parse_error


@pytest.mark.parametrize("header", ["ACK chunk", "ack [chunk]", "ACK_CHUNK", "ACK _chunk", "ACK", "Ack  chunk", "ACK\t[chunk]"])
@pytest.mark.parametrize("split", [1, 7, 1000])
def test_ack_headers_never_escape(header: str, split: int) -> None:
    text = f"{header} 1/2 (nonce=AbC_123)\nFinal answer."
    filt = AckChunkReasoningFilter()
    result = "".join(filt.feed(text[i:i + split]) for i in range(0, len(text), split)) + filt.finish()
    assert result == "Final answer."


@pytest.mark.parametrize("effort", ["", "  ", "off"])
def test_empty_effort_omits_flag(effort: str) -> None:
    assert effort_cli_args(effort) == []


def test_worker_step_drift_rotates() -> None:
    binding = SlotBinding(turns=1, bound_cid="cid", last_step_idx=1)
    probe = ReuseProbe(reused=True, run_cid="cid", resume_base_idx=7)
    assert decide_slot_reuse(probe, binding) is SlotReuseVerdict.ROTATE_MISMATCH
    assert decide_slot_reuse(ReuseProbe(reused=True, run_cid="cid", resume_base_idx=2), binding) is SlotReuseVerdict.REUSE


def test_usage_recovery_never_borrows_prior_turn(tmp_path: Path) -> None:
    import json
    from agy_runtime.cap_usage_recovery import RecoveredUsageSnapshot, recover_step_usage_snapshot
    path = tmp_path / "transcript.jsonl"
    path.write_text(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 6, "input_tokens": 100, "output_tokens": 0}) + "\n")
    empty = RecoveredUsageSnapshot()
    assert recover_step_usage_snapshot("cid", empty, select_transcript_fn=lambda _: path, min_step_index=7) is empty
    path.write_text(path.read_text() + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 7, "input_tokens": 200, "output_tokens": 5}) + "\n")
    recovered = recover_step_usage_snapshot("cid", empty, select_transcript_fn=lambda _: path, min_step_index=7)
    assert recovered.last_step_usage == (7, 200, None, 5)


def test_eviction_preserves_busy_and_other_conversations() -> None:
    import threading
    from typing import Any
    from agy_runtime.persistent_worker_adapter import AgyPersistentWorkerPool
    from core.stdio_resident.types import SlotState
    wrapper: Any = AgyPersistentWorkerPool()
    def entry(key: str, lease: str | None = None) -> Any:
        return SimpleNamespace(slot_id=key, dead=False, lease_id=lease, state=SlotState.READY, affinity_key=SimpleNamespace(chat_key=key), handle=SimpleNamespace(generation=1))
    idle, busy, other = entry("idle"), entry("busy", "active"), entry("other")
    slots = {e.slot_id: e for e in (idle, busy, other)}
    killed = []
    def close_if_idle(slot_id: str, _generation: int) -> bool:
        killed.append(slot_id)
        del slots[slot_id]
        return True
    wrapper._pool = SimpleNamespace(_cv=threading.Condition(), _slots=slots, close_if_idle=close_if_idle)
    wrapper._slot_bindings = {"idle": SlotBinding(1, "cid"), "busy": SlotBinding(1, "cid"), "other": SlotBinding(1, "different")}
    wrapper._cid_to_chat_key["cid"] = "idle"
    wrapper._cid_to_chat_key["different"] = "other"
    assert wrapper.evict_conversation(cid="cid") == 1
    assert killed == ["idle"]
    assert busy.lease_id == "active"
    assert set(slots) == {"busy", "other"}
    assert wrapper._slot_bindings["busy"].bound_cid == "cid"
    assert wrapper._cid_to_chat_key["different"] == "other"


def test_phase_a_callback_precedes_final_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import Any
    from agy_runtime import chunk_delivery_adapter as adapter
    from core.lossless_contracts import LosslessLimits
    from core.lossless_delivery_policy import ChunkDeliveryOptions, DeliveryHooks
    from core.lossless_fsm import SessionSnapshot, SessionState
    order = []
    opts = ChunkDeliveryOptions(1, "test", lambda _: None, hooks=DeliveryHooks(on_phase_a_complete=lambda: order.append("anchor")))
    ctx: Any = adapter._DeliveryContext(b"prompt", LosslessLimits(), None, SimpleNamespace(stdout=None), [], opts, None)
    monkeypatch.setattr(adapter, "open_ack_reader", lambda *_a, **_k: None)
    monkeypatch.setattr(adapter, "_deliver_synthetic", lambda _c, s, _f: (order.append("ack") or s, None))
    monkeypatch.setattr(adapter, "_write_frame", lambda _c, s, _f: (order.append("final") or s, None))
    result = adapter._execute_delivery(ctx, SessionSnapshot(SessionState.INIT, active_epoch=1), [object(), object(), object()])
    assert result.ok
    assert order == ["ack", "ack", "anchor", "final"]


def test_progress_probe_reads_live_run_timestamp() -> None:
    from agy_runtime.lossless_streaming_delivery import build_delivery_options
    from core.lossless_contracts import LosslessLimits
    run = SimpleNamespace(transcript_activity_ts=None, last_producer_activity_ts=10.0)
    opts = build_delivery_options(run, LosslessLimits())
    assert opts.sqlite_progress_probe is not None
    assert opts.sqlite_progress_probe() == 10.0
    run.transcript_activity_ts = 20.0
    assert opts.sqlite_progress_probe() == 20.0


def test_stdin_failure_captures_redacted_bounded_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    from typing import Any
    from agy_runtime import chunk_delivery_adapter as adapter
    from core.lossless_contracts import LosslessLimits
    from core.lossless_delivery_policy import ChunkDeliveryOptions
    monkeypatch.setenv("CHILD_DIAGNOSTICS_MAX_STDERR_BYTES", "256")
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stderr.write('unknown --effort; api_key=SECRET_VALUE'); sys.exit(2)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        proc.wait(timeout=5)
        from core.lossless_fsm import SessionSnapshot, SessionState
        guard = SimpleNamespace(teardown_process=lambda _p: proc.stderr.close())
        ctx: Any = adapter._DeliveryContext(b"prompt", LosslessLimits(), guard, proc, [], ChunkDeliveryOptions(1, "test", lambda _: None), None)
        result = adapter._finalize_failure(ctx, SessionSnapshot(SessionState.INIT, active_epoch=1), adapter._io_err(1, 1, "stdin_write_failed"))
        diagnostic = result.stderr_tail
        assert "unknown --effort" in diagnostic
        assert "SECRET_VALUE" not in diagnostic
        assert len(diagnostic.encode()) <= 256
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_terminal_error_is_preserved_in_passthrough() -> None:
    from core.sse_terminal_contract import TerminalErrorRecord, TerminalReasonCode, format_terminal_error_sse
    from tests.passthrough_stream_testlib import content, run_stream
    terminal = format_terminal_error_sse(TerminalErrorRecord(reason_code=TerminalReasonCode.UPSTREAM_EOF)).encode()
    outcome, written = run_stream(content("partial") + terminal)
    wire = b"".join(written)
    assert outcome.error_emitted
    assert b'"reason_code": "UPSTREAM_EOF"' in wire
    assert b"MISSING_FINISH_REASON" not in wire
    assert wire.count(b"data: [DONE]") == 1


def test_reasoning_repetition_is_independent_of_content() -> None:
    from adapters.passthrough_adapter import PassthroughLimits, _RepetitionLoop, _SseRelay
    relay = _SseRelay(lambda _: None, None, PassthroughLimits(repetition_guard_enabled=True, repetition_max_repeats=3, repetition_max_token_len=32), {})
    relay._check_repetition(0, "abcdefgh ")
    relay._check_repetition(0, "abcdefgh ", reasoning=True)
    assert relay.guards[0] is not relay.reasoning_guards[0]
    with pytest.raises(_RepetitionLoop):
        for _ in range(100):
            relay._check_repetition(0, "abcdefgh ", reasoning=True)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch):
    import importlib.util
    monkeypatch.setenv("AGY_BRIDGE_KEY", "test-agy-reliability")
    path = Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge" / "server.py"
    spec = importlib.util.spec_from_file_location("agy_multiturn_test_server", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_plain_chat_continuity_is_scoped_by_cwd_and_principal(server, monkeypatch: pytest.MonkeyPatch) -> None:
    scopes = []
    monkeypatch.setattr(server, "_new_flag", lambda *_: True)
    monkeypatch.setattr(server, "_CONTINUITY", SimpleNamespace(resolve=lambda _m, scope: scopes.append(scope) or "chat"))
    req = {"model": "model", "messages": [{"role": "user", "content": "Hi"}]}
    for cwd, token in (("/a", "one"), ("/b", "one"), ("/a", "two")):
        chat, invalid, scope = server._resolve_chat_context({"Authorization": token}, {"cwd": cwd}, req, review_profile="standard")
        assert chat == "chat" and not invalid and scope
    assert len(set(scopes)) == 3
    assert all("one" not in scope and "two" not in scope for scope in scopes)


def test_phase_a_reanchors_after_acks(server, monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    tail = SimpleNamespace(_brain_dir=None, _conv_dir=None, base_idx=2, poll_watermark=2, _offset=20,
                           bind=lambda cid: events.append(("bind", cid)), start=lambda: events.append(("start",)))
    run = SimpleNamespace(_tail=tail, _phase_a_cid="a" * 32, run_cid="a" * 32)
    monkeypatch.setattr(server, "_select_transcript_path", lambda *_a, **_kw: Path("transcript"))
    monkeypatch.setattr(server, "_transcript_anchor", lambda *_a, **_kw: (5, 106_000))
    monkeypatch.setattr(server, "_db_path_for", lambda *_a, **_kw: Path("steps.db"))
    monkeypatch.setattr(server, "_sqlite_max_idx", lambda *_: (6, None))
    server.Run._on_phase_a_complete(run)
    assert tail.base_idx == tail.poll_watermark == 7
    assert tail._offset == 106_000
    assert events == [("bind", "a" * 32), ("start",)]


def test_phase_a_init_does_not_bind_tail() -> None:
    import json
    from agy_runtime.lossless_streaming_delivery import _make_phase_a_init_forwarder
    calls = []
    run = SimpleNamespace(_lossless_chunked=True, _tail=SimpleNamespace(bind=calls.append))
    _make_phase_a_init_forwarder(run)(json.dumps({"event": "init", "conversation_id": "cid"}))
    assert getattr(run, "_phase_a_cid") == "cid"
    assert not calls


def test_planner_ack_is_not_final_content(server) -> None:
    import threading
    emitted = []
    tail = server._TranscriptTail(emit=lambda *args: emitted.append(args), stop_event=threading.Event(), done_event=threading.Event(), resumed=False,
                                 emit_content=lambda *args: emitted.append(args), run_ref=SimpleNamespace(_lossless_chunked=True))
    tail._emit_planner_content({"content": "ACK chunk 1/2 (nonce=abc)"}, 4)
    assert not emitted
    assert not tail._plain_final


@pytest.mark.parametrize("tag", ["thought", "think", "thinking", "analysis"])
def test_orphan_reasoning_is_stripped_by_stream_normalizer(tag: str) -> None:
    from core.tool_emulation import StreamNormalizer
    content, reasoning = [], []
    normalizer = StreamNormalizer(content.append, reasoning.append, lambda _: None, strict_live=True)
    normalizer.feed(f"</{tag}>Final answer")
    normalizer.finish()
    assert "".join(content) == "Final answer"


@pytest.mark.parametrize("limit", [0.0, 5.0])
def test_reasoning_stall_is_opt_in(server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: float) -> None:
    import json
    import queue
    import time
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(json.dumps({"reasoning_only_max_s": limit}))
    monkeypatch.setattr(server, "DYNAMIC_CONFIG_PATH", cfg)
    handler = server.Handler.__new__(server.Handler)
    monkeypatch.setattr(handler, "_job_client_gone", lambda: False)
    events = queue.Queue()
    events.put(("pump_error", "finished normally by test"))
    run = SimpleNamespace(started=time.monotonic(), got_event=True, first_reasoning_at=time.monotonic() - 10, first_content_at=None, q=events)
    out = handler._execute(run, lambda _: True, lambda _: True, lambda _: True, None)
    assert out.get("timeout_phase") == ("reasoning_stall" if limit else None)
    assert out["state"] == ("timeout" if limit else "pump_error")


def test_committed_unfinished_tool_turn_emits_terminal_error_even_with_v2_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import Any
    from agy_runtime.sse_body_runner import _SseBodyRunner
    monkeypatch.setenv("BRIDGE_HONEST_TERMINATION_V2_ENABLED", "0")
    frames = []
    turn = SimpleNamespace(ok=False, error=None, calls=[], finish=lambda: None)
    session = SimpleNamespace(handler=SimpleNamespace(_error_body=lambda *_: None), resilience=True, tool_turn=turn,
                              ctx={"stream_committed": True}, disconnected=False, emit=frames.append)
    runner: Any = _SseBodyRunner.__new__(_SseBodyRunner)
    runner.s, runner.delivery_fsm = session, SimpleNamespace(wire_committed=True)
    runner.finish({"reasoning": "partial"})
    wire = "".join(frames)
    assert wire.startswith("event: error\ndata: ")
    assert '"terminal": true' in wire and '"reason_code": "UPSTREAM_EOF"' in wire
    assert wire.endswith("data: [DONE]\n\n")


def test_transcript_repeated_reads_and_old_steps_are_not_activity(server) -> None:
    import json
    import threading
    activities = []
    tail = server._TranscriptTail(emit=lambda *_: True, stop_event=threading.Event(), done_event=threading.Event(), resumed=False, on_activity=lambda: activities.append(True))
    tail.base_idx = 7
    raw = json.dumps({"type": "PLANNER_RESPONSE", "step_index": 7, "content": ""}).encode()
    tail._emit_record(raw)
    tail._emit_record(raw)
    tail._emit_record(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 6}).encode())
    assert len(activities) == 1
    assert tail.last_step_idx == 7


def test_render_gate_receives_emulation_mode(server, monkeypatch: pytest.MonkeyPatch) -> None:
    from agy_runtime import lossless_prompt_facade as facade
    seen = []
    monkeypatch.setattr(facade, "evaluate_delivery_gate", lambda *_a, **kw: seen.append(kw["tool_emulation"]) or SimpleNamespace(action=None))
    server._messages_to_prompt([{"role": "user", "content": "Hi"}], tool_emulation=True)
    assert seen == [True]
