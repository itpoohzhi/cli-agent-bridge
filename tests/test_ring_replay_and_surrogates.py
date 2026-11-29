"""Tests for B-03 (surrogates), B-04 (clear_ring_memory), B-05 (overflow), B-06 (replay SSE)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

try:
    _JSONSCHEMA: Any = importlib.import_module("jsonschema")
except ModuleNotFoundError:
    _JSONSCHEMA = None

from core.backend_adapter import ToolCall, ToolFunction, TurnResult, Usage
from core.http_post_dispatch import _render_native, dispatch_route
from core.ingress_surrogate_guard import (
    InvalidSurrogateError,
    has_lone_surrogate,
    validate_no_lone_surrogates,
)
from core.stream_framing import build_stream_error_chunk
from core.stream_fsm.types import EmitToolCall
from core.turn_owner_policy import hash_owner_token
from core.turn_ring_policy import (
    SUBSCRIBER_QUEUE_MAX_ENV,
    BufferedTurnEvent,
    StreamSubscriber,
    subscriber_queue_max,
)
from core.turn_session_manager import (
    GapDetectedError,
    TurnBuffer,
    TurnSessionManager,
    compute_turn_key,
)
from core.usage_wire import build_wire_usage

OPENAI_CHUNK_SCHEMA: dict[str, Any] = json.loads(
    '{"type":"object","required":["id","object","created","model","choices"],"properties":{"id":{"type":"string","minLength":1},"object":{"const":"chat.completion.chunk"},"created":{"type":"integer"},"model":{"type":"string"},"choices":{"type":"array","items":{"type":"object","required":["index","delta","finish_reason"],"properties":{"index":{"type":"integer","minimum":0},"finish_reason":{"type":["string","null"]},"delta":{"type":"object","properties":{"content":{"type":"string"},"reasoning_content":{"type":"string"},"tool_calls":{"type":"array","items":{"type":"object","required":["index","id","type","function"],"properties":{"index":{"type":"integer","minimum":0},"id":{"type":"string","minLength":1},"type":{"const":"function"},"function":{"type":"object","required":["arguments"],"properties":{"name":{"type":"string"},"arguments":{"type":"string"}}}}}}}}}}},"usage":{"type":"object","additionalProperties":false,"required":["prompt_tokens","completion_tokens","total_tokens"],"properties":{"prompt_tokens":{"type":"integer","minimum":0},"completion_tokens":{"type":"integer","minimum":0},"total_tokens":{"type":"integer","minimum":0},"prompt_tokens_details":{"type":"object","additionalProperties":false,"properties":{"cached_tokens":{"type":"integer","minimum":0}}},"completion_tokens_details":{"type":"object","additionalProperties":false,"properties":{"reasoning_tokens":{"type":"integer","minimum":0}}}}},"error":{"type":"object","required":["message","type","code"],"properties":{"message":{"type":"string"},"type":{"type":"string"},"code":{"type":["string","null"]},"param":{"type":["string","null"]}}}}}'
)


_USAGE_REQ = {"prompt_tokens", "completion_tokens", "total_tokens"}
_USAGE_ALL = _USAGE_REQ | {"prompt_tokens_details", "completion_tokens_details"}


def _validate_chunk(chunk: dict[str, Any]) -> None:
    assert isinstance(chunk.get("id"), str) and chunk["id"]
    assert chunk.get("object") == "chat.completion.chunk"
    assert isinstance(chunk.get("created"), int) and isinstance(chunk.get("model"), str)
    assert isinstance(chunk.get("choices"), list)
    assert all({"index", "delta", "finish_reason"} <= set(c) for c in chunk["choices"])
    if "usage" in chunk:
        assert _USAGE_REQ <= set(chunk["usage"]) <= _USAGE_ALL
    if "error" in chunk:
        assert {"message", "type", "code"} <= set(chunk["error"])
    if _JSONSCHEMA is not None:
        _JSONSCHEMA.validate(chunk, OPENAI_CHUNK_SCHEMA)


def _data_lines(frame: str) -> list[str]:
    return [ln[6:].strip() for ln in frame.splitlines() if ln.startswith("data: ")]


def _drain_sub(sub: StreamSubscriber) -> list[BufferedTurnEvent]:
    out: list[BufferedTurnEvent] = []
    while True:
        ok, ev = sub.next_event(0.05)
        assert ok
        if ev is None:
            return out
        out.append(ev)


def _make_route(
    req: dict[str, Any], rej: list[tuple[int, str, str]], tx: Any
) -> SimpleNamespace:
    chat = SimpleNamespace(value="", keyed=False, route="nokey")
    host = SimpleNamespace(
        BACKENDS={"droid": object()},
        PassthroughAdapter=type("_PT", (), {}),
        RPC_NAMESPACE="rpc",
        SOURCES_CACHE_KEY_ONLY=("prompt_cache_key",),
        resolve_chat_key=lambda *_a, **_kw: chat,
        _is_title_request=lambda *_a: False,
        compute_tools_budget_overhead=lambda *_a: 0,
        _tool_choice_none=lambda *_a: False,
        build_tool_schemas=lambda *_a: None,
        _messages_to_prompt=lambda *_a: "prompt",
        _transcribe=tx,
        _digest=lambda s: f"d:{s}",
        denied_subagent=lambda *_a: False,
        _quarantine_denial=lambda *_a: None,
    )
    h = SimpleNamespace(
        _instr_truncated=False,
        _prompt_guard=lambda *_a: (0, "-", 0),
        _trace=SimpleNamespace(subagent_id=None),
        headers={},
    )
    return SimpleNamespace(
        host=host,
        handler=h,
        ingress=SimpleNamespace(deferred_passthrough_auth=False),
        model={"backend": "droid"},
        model_id="m",
        model_len=8192,
        request=req,
        reject=lambda st, k, m: rej.append((st, k, m)) or False,
    )


def test_b03_surrogate_validator_and_compute_turn_key() -> None:
    validate_no_lone_surrogates({"messages": [{"role": "user", "content": "ok 😀"}]})
    assert not has_lone_surrogate("ok 😀")
    assert has_lone_surrogate("a\ud800b") and has_lone_surrogate("a\udfffb")
    bad_cases = (
        {"messages": [{"role": "user", "content": "a\ud800b"}]},
        {"meta": {"bad\udc00key": "ok"}},
        ["x", ("\ud800",)],
    )
    for bad in bad_cases:
        with pytest.raises(InvalidSurrogateError) as exc:
            validate_no_lone_surrogates(bad)
        assert exc.value.http_status == 400 and exc.value.code == "invalid_unicode"
        assert "codec" not in str(exc.value).lower()
    with pytest.raises(InvalidSurrogateError) as kexc:
        compute_turn_key("/tmp", "m", "s", [{"role": "user", "content": "a\ud800b"}])
    assert "codec" not in str(kexc.value).lower()


def test_b03_dispatch_route_and_transcribe_reject_lone_surrogate_400() -> None:
    rej: list[tuple[int, str, str]] = []
    called = False

    def _boom(*_a: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")

    bad_req = {"model": "m", "messages": [{"role": "user", "content": "a\ud800b"}]}
    route = _make_route(bad_req, rej, _boom)
    dispatch_route(route)
    assert len(rej) == 1 and rej[0][:2] == (400, "invalid_unicode")
    assert "codec" not in rej[0][2].lower() and not called

    rej.clear()
    route.request = {"model": "m", "messages": [{"role": "user", "content": "clean"}]}
    assert _render_native(route, {"images": [], "cwd": "/tmp"}, object()) is False
    assert called and rej[0][:2] == (400, "invalid_unicode")


def test_b04_clear_ring_memory_sets_oldest_seq_and_raises_410_gap(
    tmp_path: Path,
) -> None:
    buf = TurnBuffer(max_bytes=4096)
    for i in range(5):
        buf.append("content", f"chunk-{i}")
    buf.seal()
    assert buf.clear_ring_memory() > 0 and buf.oldest_available_seq == 6
    with pytest.raises(GapDetectedError) as exc:
        buf.subscribe(0, turn_id="srv:b04test")
    err = exc.value.to_http_payload()["error"]
    assert (err["code"], err["oldest_available_seq"], err["last_seq"]) == (
        "GAP_DETECTED",
        6,
        5,
    )
    assert buf.events_since(5, turn_id="srv:b04test") == []

    mgr = TurnSessionManager(
        state_root=tmp_path, max_total_buffer_bytes=32, max_buffered_turns=16
    )
    t1, _ = mgr.create_or_attach_turn(
        model="m",
        backend="droid",
        cwd="/tmp",
        messages=[{"role": "user", "content": "q1"}],
        owner_token_hash=hash_owner_token("tok-b04"),
    )
    t1.buffer.append("content", "x" * 64)
    mgr.complete_turn_from_result(t1, TurnResult(state="done", rc=0, text="x" * 64))
    assert t1.buffer.oldest_available_seq == t1.buffer.last_seq + 1
    with pytest.raises(GapDetectedError):
        t1.buffer.subscribe(0, turn_id=t1.turn_id)


def test_b05_subscriber_overflow_env_cap_and_explicit_gap_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(SUBSCRIBER_QUEUE_MAX_ENV, raising=False)
    assert subscriber_queue_max() == 4096
    monkeypatch.setenv(SUBSCRIBER_QUEUE_MAX_ENV, "32")
    assert subscriber_queue_max() == 32 and StreamSubscriber().maxsize == 32
    monkeypatch.setenv(SUBSCRIBER_QUEUE_MAX_ENV, "bad")
    assert subscriber_queue_max() == 4096
    monkeypatch.delenv(SUBSCRIBER_QUEUE_MAX_ENV, raising=False)
    mgr = TurnSessionManager(state_root=tmp_path)
    turn, _ = mgr.create_or_attach_turn(
        model="m",
        backend="droid",
        cwd="/tmp",
        messages=[{"role": "user", "content": "ovf"}],
        owner_token_hash=hash_owner_token("tok-b05"),
    )
    _, sub = turn.buffer.subscribe(0, turn_id=turn.turn_id)
    assert sub is not None and sub.maxsize == 4096
    for i in range(5000):
        turn.buffer.append("content", f"c{i}")
    turn.buffer.append("done", {"finish_reason": "stop"})
    turn.buffer.seal()
    assert sub.overflowed and sub.dropped_count >= 905
    assert turn.buffer.subscriber_overflow_count == 1
    drained = _drain_sub(sub)
    assert len(drained) == 4097
    lines = _data_lines(
        drained[-1].to_sse_frame(completion_id="cid-b05", created=1700000000, model="m")
    )
    assert "[DONE]" not in lines
    chunk = json.loads(lines[0])
    _validate_chunk(chunk)
    err = chunk["error"]
    assert (err["type"], err["code"], err["last_delivered_seq"]) == (
        "stream_gap_error",
        "stream_gap_error",
        4096,
    )


def test_b06_replay_sse_tool_calls_and_usage_match_live_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = TurnBuffer()
    buf.append("reasoning", "thinking")
    buf.append("content", "answer")
    buf.append("tool_call", {"function": {"name": "bash", "arguments": '{"cmd":"ls"}'}})
    tc = ToolCall(1, "call_abc", ToolFunction(name="read", arguments="{}"))
    buf.append("tool_call", tc)
    buf.set_usage(Usage(input_tokens=100, output_tokens=20, cache_read_tokens=40))
    buf.append("done", {"finish_reason": "stop", "usage": dict(buf.usage)})

    fsm_buf = TurnBuffer()
    emit = [EmitToolCall(call_id="call_fsm", name="bash", arguments="{}", index=2)]
    monkeypatch.setattr(fsm_buf._fsm, "feed", lambda _c, epoch=1: emit)  # noqa: SLF001
    ev0 = fsm_buf.feed_fsm_chunk("x")[0]
    assert (ev0.payload["index"], ev0.payload["id"], ev0.payload["type"]) == (
        2,
        "call_fsm",
        "function",
    )
    live_usage, _ = build_wire_usage(100, 20, 40, input_includes_cache=True)
    for ev in buf.events_since(0):
        lines = _data_lines(
            ev.to_sse_frame(completion_id="cid-p", created=1700000000, model="gpt-5")
        )
        chunk = json.loads(lines[0])
        _validate_chunk(chunk)
        if ev.kind == "tool_call":
            item = chunk["choices"][0]["delta"]["tool_calls"][0]
            assert (
                isinstance(item["index"], int)
                and item["id"]
                and item["type"] == "function"
            )
        if ev.kind == "done":
            assert "cache_read_tokens" not in chunk["usage"]
            assert chunk["usage"] == live_usage and lines[-1] == "[DONE]"


def test_b06_replay_error_matches_live_schema_and_done_contract() -> None:
    err_payload = {
        "message": "upstream broke",
        "type": "proxy_error",
        "code": "failed_backend",
    }
    err_ev = BufferedTurnEvent(9, 1700000000.0, "error", err_payload, 32)
    frame = err_ev.to_sse_frame(
        completion_id="cid-p", created=1700000000, model="gpt-5"
    )
    lines = _data_lines(frame)
    assert (
        len(lines) == 2 and lines[-1] == "[DONE]" and frame.endswith("data: [DONE]\n\n")
    )
    replay_err = json.loads(lines[0])
    live_err = build_stream_error_chunk(
        message="upstream broke",
        model="gpt-5",
        code="failed_backend",
        error_type="proxy_error",
        completion_id="cid-p",
        created=1700000000,
    )
    _validate_chunk(replay_err)
    _validate_chunk(live_err)
    assert replay_err == live_err
