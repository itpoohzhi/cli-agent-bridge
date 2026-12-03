"""Red repro tests: Claude stream-json turn wire + terminal reconciliation.

Covers VER-001 (wire purity), VER-002 (per-turn options) and VER-005
(terminal text reconciliation for claude-stream-json).
"""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any

import pytest

from core.backend_routing_models import Transcript
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.claude_turn_wire import (
    build_claude_turn_options,
    encode_user_turn,
)
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.terminal_reconcile import (
    RECONCILE_PROTOCOLS,
    TerminalTextReconciler,
    should_reconcile_protocol,
)

_MISSING = object()


def _call(target: Any, *args: Any, **kwargs: Any) -> Any:
    """Call target with only the keyword arguments it actually declares."""
    params = inspect.signature(target).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return target(*args, **kwargs)
    kept = {k: v for k, v in kwargs.items() if k in params}
    return target(*args, **kept)


def _driver() -> Any:
    try:
        return ClaudeStreamJsonDriver()
    except TypeError:
        return object.__new__(ClaudeStreamJsonDriver)


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, _MISSING)
    return getattr(obj, name, _MISSING)


def _noisy_ctx() -> dict[str, Any]:
    return {
        "session_id": "s1",
        "rpc": _call(Transcript),
        "_committed_slot_sink": [],
        "_register_pgid": object(),
        "turn_sandbox": "/tmp/x",
        "cwd": "/tmp",
        "review_profile": "standard",
        "zero_canon_root": None,
        "keyed_zero_canon": False,
        "new_thread": True,
        "model": "claude-sonnet-5-5",
        "effort": "high",
    }


def _decode_wire(raw: bytes) -> dict[str, Any]:
    assert isinstance(raw, bytes) and raw.endswith(b"\n")
    obj = json.loads(raw.decode("utf-8"))
    assert isinstance(obj, dict)
    return obj


def test_encode_turn_minimal_wire() -> None:
    expected = {
        "type": "user",
        "message": {"role": "user", "content": "Привет"},
        "session_id": "session-1",
    }
    ctx = {"session_id": "session-1"}
    assert _decode_wire(_driver().encode_turn("Привет", ctx)) == expected
    assert _decode_wire(encode_user_turn("Привет", ctx)) == expected


def test_encode_turn_drops_internal_context_keys() -> None:
    wire = _decode_wire(_driver().encode_turn("Hi", _noisy_ctx()))
    assert set(wire) == {"type", "message", "session_id"}
    assert wire["message"] == {"role": "user", "content": "Hi"}
    assert wire["session_id"] == "s1"


def test_encode_turn_omits_empty_session_id() -> None:
    wire = _decode_wire(_driver().encode_turn("Hi", {"session_id": "", "rpc": _call(Transcript)}))
    assert "session_id" not in wire
    assert set(wire) == {"type", "message"}


def _base_options() -> dict[str, Any]:
    return {"wrapper": "claude --print", "verbose": True}


def _build(base: dict[str, Any], **kwargs: Any) -> Any:
    return build_claude_turn_options(base, SimpleNamespace(**kwargs))


def test_build_turn_options_tools_suppressed() -> None:
    base = _base_options()
    snapshot = dict(base)
    opts = _build(
        base,
        model="claude-sonnet-5-5",
        effort="max",
        emulate_tools=True,
        slot_profile="tools-suppressed",
    )
    assert base == snapshot
    assert _field(opts, "model") == "claude-sonnet-5-5"
    assert _field(opts, "effort") == "xhigh"
    assert _field(opts, "include_partial_messages") is True
    assert _field(opts, "emulate_tools") is True
    assert _field(opts, "suppress_builtin_tools") is True
    env = SimpleNamespace(
        model="claude-sonnet-5-5",
        effort="max",
        emulate_tools=True,
        slot_profile="tools-suppressed",
    )
    driver_opts = _driver().build_turn_options(base, env)
    assert _field(driver_opts, "effort") == "xhigh"
    assert _field(driver_opts, "suppress_builtin_tools") is True
    assert base == snapshot


def test_build_turn_options_haiku_off_maps_to_low() -> None:
    opts = _build(
        _base_options(),
        model="claude-haiku-5-5",
        effort="off",
        emulate_tools=False,
        slot_profile="default",
    )
    assert _field(opts, "effort") == "low"


@pytest.mark.parametrize("effort", ["default", ""])
def test_build_turn_options_omits_default_effort(effort: str) -> None:
    base = _base_options()
    opts = _build(
        base,
        model="claude-sonnet-5-5",
        effort=effort,
        emulate_tools=False,
        slot_profile="default",
    )
    assert "effort" not in base
    assert _field(opts, "effort") in (None, _MISSING)


def test_build_turn_options_emulate_unsuppressed() -> None:
    opts = _build(
        _base_options(),
        model="claude-sonnet-5-5",
        effort="high",
        emulate_tools=True,
        slot_profile="emulate-unsuppressed",
    )
    assert _field(opts, "emulate_tools") is True
    assert _field(opts, "suppress_builtin_tools") is False


def _reconciler() -> Any:
    return TerminalTextReconciler(enabled=should_reconcile_protocol("claude-stream-json"))


def _chunk(**kwargs: Any) -> Any:
    return _call(DecodedChunk, **kwargs)


def _feed(reconciler: Any, chunk: Any) -> Any:
    return reconciler.apply(chunk)


def _text(out: Any) -> str:
    if isinstance(out, (list, tuple)):
        return "".join(_text(item) for item in out)
    value = _field(out, "text")
    return value if isinstance(value, str) else ""


def test_claude_stream_json_is_reconciled() -> None:
    assert should_reconcile_protocol("claude-stream-json") is True
    assert "claude-stream-json" in RECONCILE_PROTOCOLS


def test_terminal_result_dedups_replayed_tool_call_text() -> None:
    body = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'
    usage = {"input_tokens": 11, "output_tokens": 7}
    rec = _reconciler()
    _feed(rec, _chunk(kind="text_delta", text=body))
    out = _feed(rec, _chunk(kind="result", text=body, usage=usage, is_terminal=True))
    assert _text(out) == ""
    assert _field(out, "is_terminal") is True
    assert _field(out, "usage") == usage


def test_terminal_result_keeps_two_distinct_tool_calls() -> None:
    first = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'
    second = '<tool_call>{"name":"read_file","arguments":{"path":"b.py"}}</tool_call>'
    rec = _reconciler()
    streamed = _text(_feed(rec, _chunk(kind="text_delta", text=first + second)))
    terminal = _text(
        _feed(rec, _chunk(kind="result", text=first + second, is_terminal=True))
    )
    assert (streamed + terminal).count(first) == 1
    assert (streamed + terminal).count(second) == 1
    assert "<tool_call>" not in terminal


def test_terminal_result_emits_only_unseen_tail() -> None:
    rec = _reconciler()
    _feed(rec, _chunk(kind="text_delta", text="ABC"))
    out = _feed(rec, _chunk(kind="result", text="ABCDEF", is_terminal=True))
    assert _text(out).strip() == "DEF"
