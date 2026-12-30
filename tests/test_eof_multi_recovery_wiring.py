"""L1/L2 regression tests for opt-in EOF multi-block tool-call recovery wiring."""

from __future__ import annotations

import json
from typing import Any

import pytest

from core.tool_emulation import (
    TOOL_CALL_CLOSE,
    TOOL_CALL_OPEN,
    LiveParserError,
    StreamNormalizer,
    ToolCallParser,
    build_tool_schemas,
)
from core.tool_post_call_policy import PostCallPolicy

_FLAG = "BRIDGE_TOOL_EOF_MULTI_RECOVERY_ENABLED"
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
_TOOLS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": "search_files", "parameters": _SCHEMA}},
]
_SCHEMAS = build_tool_schemas(_TOOLS)


def _call(path: str) -> dict[str, Any]:
    return {"name": "search_files", "arguments": {"path": path}}


def _unclosed(payload: str) -> str:
    return f"{TOOL_CALL_OPEN}{payload}\n"


def _unclosed_calls(*paths: str) -> str:
    return "".join(_unclosed(json.dumps(_call(path))) for path in paths)


def _make_normalizer(tool_schemas: dict[str, Any] | None) -> StreamNormalizer:
    normalizer = StreamNormalizer(strict_live=True, tool_schemas=tool_schemas)
    normalizer.configure_post_call_policy(
        PostCallPolicy(json_repair_enabled=True, envelope_reconstruct_enabled=True),
    )
    return normalizer


def _drive(normalizer: StreamNormalizer, wire: str, chunk_size: int | None) -> None:
    size = chunk_size or len(wire)
    for start in range(0, len(wire), size):
        normalizer.feed(wire[start : start + size])
    normalizer.finish()


def _run_stream(
    wire: str,
    *,
    chunk_size: int | None = None,
    tool_schemas: dict[str, Any] | None = _SCHEMAS,
) -> StreamNormalizer:
    normalizer = _make_normalizer(tool_schemas)
    _drive(normalizer, wire, chunk_size)
    return normalizer


def _assert_fail_closed(
    wire: str,
    *,
    tool_schemas: dict[str, Any] | None = _SCHEMAS,
) -> LiveParserError:
    """The stream must raise, and must not have emitted any call before raising."""
    normalizer = _make_normalizer(tool_schemas)
    with pytest.raises(LiveParserError) as exc_info:
        _drive(normalizer, wire, None)
    assert normalizer.tool_calls == []
    return exc_info.value


def test_default_flag_off_keeps_unclosed_multi_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    error = _assert_fail_closed(_unclosed_calls("a.py", "b.py", "c.py"))
    assert error.error_kind == "unclosed_tool_call"


@pytest.mark.parametrize("chunk_size", [None, 1, 7])
def test_flag_on_recovers_triple_unclosed_chunk_invariant(
    monkeypatch: pytest.MonkeyPatch,
    chunk_size: int | None,
) -> None:
    monkeypatch.setenv(_FLAG, "true")
    normalizer = _run_stream(_unclosed_calls("a.py", "b.py", "c.py"), chunk_size=chunk_size)
    assert normalizer.tool_calls == [
        {"name": "search_files", "arguments": {"path": "a.py"}},
        {"name": "search_files", "arguments": {"path": "b.py"}},
        {"name": "search_files", "arguments": {"path": "c.py"}},
    ]


def test_flag_on_recovers_adjacent_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    wire = f"{TOOL_CALL_OPEN}{json.dumps(_call('a.py'))} {json.dumps(_call('b.py'))}"
    assert _run_stream(wire).tool_calls == [_call("a.py"), _call("b.py")]


def test_flag_on_open_tag_inside_json_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    tagged_path = f"a{TOOL_CALL_OPEN}b.py"
    normalizer = _run_stream(_unclosed_calls(tagged_path, "c.py"))
    assert normalizer.tool_calls == [_call(tagged_path), _call("c.py")]


def test_flag_on_without_schemas_stays_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    _ = _assert_fail_closed(_unclosed_calls("a.py", "b.py", "c.py"), tool_schemas=None)


def test_flag_on_direct_tool_call_parser_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "true")
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    parser = ToolCallParser(
        texts.append,
        calls.append,
        strict_live=True,
        tool_schemas=_SCHEMAS,
    )
    parser.configure_json_repair(True)
    parser.feed(_unclosed_calls("a.py", "b.py", "c.py"))
    parser.finish()
    assert len(calls) == 3


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(f'{TOOL_CALL_OPEN}{{"arg', id="truncated"),
        pytest.param(
            _unclosed('{"name":"search_files","arguments":{"path":"a.py","path":"b.py"}}'),
            id="duplicate_key",
        ),
        pytest.param(_unclosed('{"name":"search_files","arguments":{"path":NaN}}'), id="nan"),
        pytest.param(_unclosed('{"name":"search_files","arguments":{"path":1e400}}'), id="overflow"),
        pytest.param(_unclosed('{"name":"/tmp/x","arguments":{"path":"a.py"}}'), id="path_as_name"),
        pytest.param(
            _unclosed('{"name":"search_files","arguments":{"name":"other","path":"a.py"}}'),
            id="name_conflict",
        ),
        pytest.param(
            _unclosed('{"name":"unknown_tool","arguments":{"path":"a.py"}}'),
            id="undeclared_tool",
        ),
        pytest.param(
            _unclosed('{"name":"search_files","arguments":{"path":"a.py","extra":"x"}}'),
            id="schema_invalid_extra",
        ),
        pytest.param(TOOL_CALL_CLOSE, id="stray_close_tag"),
    ],
)
def test_flag_on_invalid_tail_emits_zero_calls(monkeypatch: pytest.MonkeyPatch, tail: str) -> None:
    monkeypatch.setenv(_FLAG, "true")
    _ = _assert_fail_closed(_unclosed_calls("a.py", "b.py") + tail)
