"""L1 regressions for H5 extra braces and all-or-nothing EOF recovery."""

from typing import Any, cast

import pytest

from core.telemetry_log_wiring import RESIDENT_INFO_LOGGERS
from core.tool_emulation import LiveParserError, StreamNormalizer, build_tool_schemas
from core.tool_envelope_reconstruct import reconstruct_tool_call
from core.tool_eof_multi_recovery import (
    FLAG_KEY,
    is_eof_multi_recovery_enabled,
    recover_eof_multi_tool_blocks,
)
from core.tool_post_call_policy import PostCallPolicy
from core.tool_tail_contract import DEFAULT_MAX_EXTRA_BRACES

_NAME = "search_files"
_ARGS = {"path": "a.py"}
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
_TOOLS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": _NAME, "parameters": _SCHEMA}}
]
_OPEN = "<tool_call>"
_ONE = '{"name":"search_files","arguments":{"path":"a.py"}}'
_TWO = '{ "arguments": {"path":"b.py"}, "name": "search_files" }'
_THREE = '{"name":"search_files","arguments":{"path":"c.py"}}'
_DUP = '{"name":"search_files","arguments":{"path":"a.py","path":"b.py"}}'
_NAN = '{"name":"search_files","arguments":{"path":NaN}}'
_BAD_ARGS = '{"name":"search_files","arguments":[]}'
_PAIR = f"{_OPEN}{_ONE} {_OPEN}{_TWO}"
_TRIPLE = f"{_PAIR} {_OPEN}{_THREE}"


def _normalize(
    body: str,
    *,
    chunk_size: int | None = None,
    json_repair_enabled: bool = True,
) -> tuple[dict[str, Any], ...]:
    normalizer = StreamNormalizer(strict_live=True, tool_schemas=build_tool_schemas(_TOOLS))
    normalizer.configure_post_call_policy(
        PostCallPolicy(
            json_repair_enabled=json_repair_enabled,
            envelope_reconstruct_enabled=True,
        )
    )
    wire = f"<tool_call>{body}</tool_call>"
    width = chunk_size if chunk_size is not None else len(wire)
    for start in range(0, len(wire), width):
        normalizer.feed(wire[start : start + width])
    normalizer.finish()
    return tuple(cast("list[dict[str, Any]]", normalizer.tool_calls))


@pytest.mark.parametrize("chunk_size", [None, 1, 7])
@pytest.mark.parametrize("extra", ["}", "}}"])
def test_h5_req_03fd76dbe950_extra_braces(extra: str, chunk_size: int | None) -> None:
    calls = _normalize(_ONE + extra, chunk_size=chunk_size)
    assert len(calls) == 1
    assert calls[0] == {"name": _NAME, "arguments": _ARGS}


def test_extra_braces_limit_and_kill_switch() -> None:
    at_limit = _normalize(_ONE + ("}" * DEFAULT_MAX_EXTRA_BRACES))
    assert at_limit == ({"name": _NAME, "arguments": _ARGS},)
    with pytest.raises(LiveParserError):
        _normalize(_ONE + ("}" * (DEFAULT_MAX_EXTRA_BRACES + 1)))
    assert _normalize(_ONE + "}", json_repair_enabled=False) == (
        {"name": _NAME, "arguments": _ARGS},
    )
    with pytest.raises(LiveParserError):
        _normalize('{"name":"/tmp/x","arguments":{"path":"a.py"}}}')
    with pytest.raises(LiveParserError):
        _normalize('{"name":"search_files","arguments":{"name":"other","path":"a.py"}}}')
    path_res = reconstruct_tool_call(
        '{"name":"/tmp/x","arguments":{"path":"a.py"}}}',
        _TOOLS,
        enabled=True,
        json_repair_enabled=True,
    )
    assert path_res.outcome == "reject"


@pytest.mark.parametrize(
    "body",
    [_DUP + "}", _NAN + "}", _ONE + "}</tool>", _ONE + "} hello", _BAD_ARGS + "}"],
)
def test_extra_braces_fail_closed(body: str) -> None:
    normalizer = StreamNormalizer(strict_live=True, tool_schemas=build_tool_schemas(_TOOLS))
    normalizer.configure_post_call_policy(
        PostCallPolicy(json_repair_enabled=True, envelope_reconstruct_enabled=True)
    )
    with pytest.raises(LiveParserError):
        normalizer.feed(f"<tool_call>{body}</tool_call>")
        normalizer.finish()
    assert normalizer.tool_calls == []


def test_reconstruction_contract() -> None:
    wrong = reconstruct_tool_call(
        _ONE + "}</tool>", _TOOLS, enabled=True, json_repair_enabled=True
    )
    assert wrong.outcome == "reject"
    assert wrong.reason == "wrong_close_tag"
    assert wrong.call is None

    acc = reconstruct_tool_call(
        '{"path":"a.py"},"name":"search_files"}',
        _TOOLS,
        enabled=True,
        json_repair_enabled=True,
    )
    assert acc.outcome == "accept"
    assert acc.call == {"name": _NAME, "arguments": _ARGS}

    extra_res = reconstruct_tool_call(
        _ONE + "}", _TOOLS, enabled=True, json_repair_enabled=True
    )
    assert extra_res.outcome == "not_applicable"


def test_resident_telemetry() -> None:
    assert "core.tool_emulation" in RESIDENT_INFO_LOGGERS


def test_eof_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    assert recover_eof_multi_tool_blocks(_TRIPLE) is None
    monkeypatch.setenv(FLAG_KEY, "1")
    assert not is_eof_multi_recovery_enabled({})
    assert not is_eof_multi_recovery_enabled({FLAG_KEY: "invalid"})
    for value in ("true", "1", " YES ", "On"):
        assert is_eof_multi_recovery_enabled({FLAG_KEY: value})


def test_eof_exact_slices() -> None:
    recover = recover_eof_multi_tool_blocks
    assert recover(_TRIPLE, enabled=True) == (_ONE, _TWO, _THREE)
    assert recover(f"{_OPEN}{_ONE} {_TWO}", enabled=True) == (_ONE, _TWO)
    literal = _ONE.replace("a.py", _OPEN)
    assert recover(_OPEN + literal + _TWO, enabled=True) == (literal, _TWO)
    assert recover(_PAIR, enabled=True, tool_names={_NAME}) == (_ONE, _TWO)
    assert recover(_PAIR, enabled=True, max_blocks=2) == (_ONE, _TWO)
    assert recover(_PAIR, enabled=True, max_blocks=0) is None
    assert recover(_TRIPLE, enabled=True, max_blocks=2) is None


@pytest.mark.parametrize(
    "tail",
    [
        '<tool_call>{"arg',
        _DUP,
        _NAN,
        _BAD_ARGS,
        _ONE.replace(_NAME, "unknown"),
        "</tool_call>",
        "garbage",
        "{}",
        "[]",
        _OPEN,
        '{"name":"x"}',
        '{"name":"search_files","arguments":{"path":1e400}}',
        '{"name":"search_files","arguments":{"path":Infinity}}',
    ],
)
def test_req_3cec75dfeafca6a9_never_drop_invalid_tail(tail: str) -> None:
    raw = f"{_PAIR} {tail}"
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names={_NAME}) is None
