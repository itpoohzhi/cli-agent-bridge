"""L1/L2/F-FSM-I2 regression tests for B:721, G:7826, PV-01, and EOF multi-block recovery."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

import pytest

from core.tool_emulation import (
    TOOL_CALL_CLOSE,
    TOOL_CALL_OPEN,
    LiveParserError,
    StreamNormalizer,
    build_tool_schemas,
)

_FLAG = "BRIDGE_TOOL_EOF_MULTI_RECOVERY_ENABLED"

_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "other",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "test_poc",
            "parameters": {
                "type": "object",
                "properties": {
                    "interpreter": {"type": "string"},
                    "script": {"type": "string"},
                    "timeout_s": {"type": "integer"},
                },
                "required": ["interpreter", "script"],
                "additionalProperties": False,
            },
        },
    },
]
_SCHEMAS = build_tool_schemas(_TOOLS)

_B721_WIRE = (
    f"{TOOL_CALL_OPEN}"
    '{"arguments":{"interpreter":"python3","name":"test_poc",'
    '"script":"print(1)","timeout_s":10}}'
    f"{TOOL_CALL_CLOSE}"
)
_G7826_WIRE = (
    f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"echo \x00broken"}}}} '
    f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"pwd"}}}}'
)
_PV01_TOOL_WIRE = f'{TOOL_CALL_OPEN}{{"name":"bash","tool":"other","arguments":{{"command":"echo 1"}}}}'
_PV01_TOOL_NAME_WIRE = f'{TOOL_CALL_OPEN}{{"name":"bash","tool_name":"other","arguments":{{"command":"echo 1"}}}}'
_PV01_EXTRA_WIRE = f'{TOOL_CALL_OPEN}{{"name":"bash","extra":1,"arguments":{{"command":"echo 1"}}}}'
_POS_TWO_BLOCK_WIRE = (
    f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"ls"}}}} '
    f'{TOOL_CALL_OPEN}{{"name":"bash","id":"call_2","arguments":{{"command":"pwd"}}}}'
)
_EXPECTED_TWO_CALLS: list[dict[str, Any]] = [
    {"name": "bash", "arguments": {"command": "ls"}},
    {"name": "bash", "arguments": {"command": "pwd"}},
]
_CHUNK_MODES: tuple[str, ...] = ("1-chunk", "1-byte", "7-byte", "random-seed-42")


@dataclass(frozen=True, slots=True)
class _RunOutcome:
    status: str
    error_kind: str
    dispatched: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]


def _split_chunks(wire: str, mode: str) -> list[str]:
    if mode == "1-chunk":
        return [wire]
    if mode == "1-byte":
        return [wire[idx : idx + 1] for idx in range(len(wire))]
    if mode == "7-byte":
        return [wire[idx : idx + 7] for idx in range(0, len(wire), 7)]
    if mode == "random-seed-42":
        rng = random.Random(42)
        chunks: list[str] = []
        pos = 0
        while pos < len(wire):
            step = rng.randint(1, 11)
            chunks.append(wire[pos : pos + step])
            pos += step
        return chunks
    raise ValueError(f"unsupported chunk mode: {mode}")


def _set_eof_flag(monkeypatch: pytest.MonkeyPatch, flag: str | None) -> None:
    if flag is None:
        monkeypatch.delenv(_FLAG, raising=False)
    else:
        monkeypatch.setenv(_FLAG, flag)


def _run_normalizer(wire: str, *, mode: str = "1-chunk") -> _RunOutcome:
    dispatched: list[dict[str, Any]] = []
    norm = StreamNormalizer(
        on_tool_call=dispatched.append,
        strict_live=True,
        tool_schemas=_SCHEMAS,
    )
    assert norm._parser is not None
    norm._parser._json_repair_enabled = True
    try:
        for chunk in _split_chunks(wire, mode):
            norm.feed(chunk)
        norm.finish()
    except LiveParserError as exc:
        return _RunOutcome("error", exc.error_kind, dispatched, norm.tool_calls)
    return _RunOutcome("ok", "", dispatched, norm.tool_calls)


def test_b721_args_only_malformed_zero_dispatch_without_name_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_eof_flag(monkeypatch, "true")
    outcome = _run_normalizer(_B721_WIRE)
    assert outcome.status == "error"
    assert outcome.error_kind == "malformed_tool_call"
    assert outcome.dispatched == []
    assert outcome.tool_calls == []


@pytest.mark.parametrize(
    "ctrl",
    [
        pytest.param("\x00", id="nul"),
        pytest.param("\x07", id="bel"),
        pytest.param("\x0b", id="vt"),
        pytest.param("\x1f", id="us"),
    ],
)
def test_g7826_control_char_and_second_tool_call_unclosed_zero_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    ctrl: str,
) -> None:
    _set_eof_flag(monkeypatch, "true")
    wire = (
        f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"echo {ctrl}broken"}}}} '
        f'{TOOL_CALL_OPEN}{{"name":"bash","arguments":{{"command":"pwd"}}}}'
    )
    outcome = _run_normalizer(wire)
    assert outcome.status == "error"
    assert outcome.error_kind == "unclosed_tool_call"
    assert outcome.dispatched == []
    assert outcome.tool_calls == []


@pytest.mark.parametrize(
    "wire",
    [
        pytest.param(_PV01_TOOL_WIRE, id="pv01_tool_alias"),
        pytest.param(_PV01_TOOL_NAME_WIRE, id="pv01_tool_name_alias"),
        pytest.param(_PV01_EXTRA_WIRE, id="pv01_extra_key"),
    ],
)
def test_pv01_extra_envelope_keys_fail_closed_zero_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    wire: str,
) -> None:
    _set_eof_flag(monkeypatch, "true")
    outcome = _run_normalizer(wire)
    assert outcome.status == "error"
    assert outcome.error_kind == "unclosed_tool_call"
    assert outcome.dispatched == []
    assert outcome.tool_calls == []


def test_positive_two_block_eof_flag_true_dispatches_two_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_eof_flag(monkeypatch, "true")
    outcome = _run_normalizer(_POS_TWO_BLOCK_WIRE)
    assert outcome.status == "ok"
    assert outcome.error_kind == ""
    assert outcome.dispatched == _EXPECTED_TWO_CALLS
    assert outcome.tool_calls == _EXPECTED_TWO_CALLS


@pytest.mark.parametrize(
    "flag",
    [
        pytest.param(None, id="default_unset"),
        pytest.param("false", id="explicit_false"),
    ],
)
def test_positive_two_block_eof_flag_disabled_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    flag: str | None,
) -> None:
    _set_eof_flag(monkeypatch, flag)
    outcome = _run_normalizer(_POS_TWO_BLOCK_WIRE)
    assert outcome.status == "error"
    assert outcome.error_kind == "unclosed_tool_call"
    assert outcome.dispatched == []
    assert outcome.tool_calls == []


@pytest.mark.parametrize(
    ("wire", "flag", "expected_status", "expected_kind", "expected_calls"),
    [
        pytest.param(_B721_WIRE, "true", "error", "malformed_tool_call", [], id="b721"),
        pytest.param(_G7826_WIRE, "true", "error", "unclosed_tool_call", [], id="g7826"),
        pytest.param(_PV01_TOOL_WIRE, "true", "error", "unclosed_tool_call", [], id="pv01_tool"),
        pytest.param(
            _PV01_TOOL_NAME_WIRE, "true", "error", "unclosed_tool_call", [], id="pv01_tool_name",
        ),
        pytest.param(_PV01_EXTRA_WIRE, "true", "error", "unclosed_tool_call", [], id="pv01_extra"),
        pytest.param(
            _POS_TWO_BLOCK_WIRE, "true", "ok", "", _EXPECTED_TWO_CALLS, id="pos2_flag_true",
        ),
        pytest.param(
            _POS_TWO_BLOCK_WIRE, "false", "error", "unclosed_tool_call", [], id="pos2_flag_false",
        ),
        pytest.param(
            _POS_TWO_BLOCK_WIRE, None, "error", "unclosed_tool_call", [], id="pos2_flag_default",
        ),
    ],
)
def test_chunk_boundary_invariance_across_all_cases(
    monkeypatch: pytest.MonkeyPatch,
    wire: str,
    flag: str | None,
    expected_status: str,
    expected_kind: str,
    expected_calls: list[dict[str, Any]],
) -> None:
    _set_eof_flag(monkeypatch, flag)
    expected = _RunOutcome(expected_status, expected_kind, expected_calls, expected_calls)
    outcomes = [_run_normalizer(wire, mode=mode) for mode in _CHUNK_MODES]
    assert all(outcome == expected for outcome in outcomes)
