"""Проверки контракта v2 без внешних зависимостей времени выполнения."""

import json
from collections.abc import Iterable, Iterator
from dataclasses import replace
from random import Random
from time import perf_counter

import pytest

from core.strict_tool_call_parser import StrictToolCallParser, calls_to_markup
from core.strict_tool_stream_v2 import (
    EmitToolCallEffect,
    StreamCompletedEffect,
    ToolStreamEffect,
    ToolStreamPhase,
    ToolStreamV2,
)
from core.tool_contract_v2 import (
    CLOSE_TAG,
    DEFAULT_MAX_FRAME_BYTES,
    OPEN_TAG,
    TOOL_CONTRACT_V2_FLAG,
    ContractVerdict,
    ToolContractCode as Code,
    ToolContractResult,
    ToolContractV2Config,
    accept_result,
    is_tool_contract_v2_enabled,
    parse_tool_block_v2,
    read_tool_contract_v2_config,
)
from core.transport_failure_contracts import ParsedToolCall

Expected = tuple[ContractVerdict, Code, str]
_OPEN, _CLOSE = OPEN_TAG.encode(), CLOSE_TAG.encode()
_BODY = b'{"id":"one","name":"t","arguments":{}}'
_BODY_TWO = _BODY.replace(b'"one"', b'"two"')
_FRAME = _OPEN + _BODY + _CLOSE
_FIRST, _SECOND = ParsedToolCall("one", "t", "{}"), ParsedToolCall("two", "t", "{}")
_OK: Expected = ContractVerdict.ACCEPT, Code.OK, accept_result((_FIRST,)).detail_class
_ENVELOPE, _LIMIT = Code.UNCLOSED_OR_WRONG_ENVELOPE, Code.KEYS_LIMIT_EXCEEDED
_DEPTH = ToolContractV2Config(max_depth=3)
_UTF8_ARGS = {"s": 'Привет 😀 " </tool_call> \\'}
_UTF8_BODY = json.dumps(
    {"id": "one", "name": "t", "arguments": _UTF8_ARGS}, ensure_ascii=False,
).encode()
_DUP = rb'{"name":"t","arguments":{"a":1,"\u0061":2}}'
_BAD_ESCAPE = rb'{"name":"t","arguments":{"a":"\x"}}'
_STRING_DUP = json.dumps({"name": "t", "arguments": r'{"a":1,"\u0061":2}'}).encode()


def _frame(body: bytes) -> bytes:
    return _OPEN + body + _CLOSE


def _rejected(code: Code, detail: str) -> Expected:
    return ContractVerdict.REJECT, code, detail


def _assert_result(
    result: ToolContractResult, expected: Expected, calls: tuple[ParsedToolCall, ...], byte_length: int,
) -> None:
    assert (result.verdict, result.code, result.detail_class) == expected
    assert result.calls == calls
    assert result.retryable is False
    assert result.terminal is True
    assert result.contract_version == "tool_call/v2"
    assert result.byte_length == byte_length
    assert result.ok is (expected[0] is ContractVerdict.ACCEPT)
    assert result.tool_dispatch_allowed is bool(calls)


def _check_stream(
    payload: bytes, widths: Iterable[int], expected: Expected,
    calls: tuple[ParsedToolCall, ...] = (), config: ToolContractV2Config | None = None,
) -> None:
    stream = ToolStreamV2(config)
    offset = 0
    effects: tuple[ToolStreamEffect, ...] = ()
    for width in widths:
        end = min(offset + width, len(payload))
        effects = stream.feed(payload[offset:end])
        offset = end
        if effects:
            assert len(effects) == 1 and isinstance(effects[0], StreamCompletedEffect)
            break
    if not effects:
        assert offset == len(payload)
        effects = stream.finish()
    state, result = stream.state, stream.result
    assert result is not None
    _assert_result(result, expected, calls, offset)
    assert effects == (*tuple(EmitToolCallEffect(call) for call in calls), StreamCompletedEffect(result))
    assert stream.total_bytes == offset
    if expected[0] is ContractVerdict.REJECT:
        assert stream.phase is ToolStreamPhase.REJECTED
        assert (state.pending_utf8, state.outside_buf, state.block_buf, state.staged_calls) == (b"", "", "", ())
    else:
        assert stream.phase is ToolStreamPhase.ACCEPTED
    assert stream.finish() == stream.feed(b"!") == ()
    assert stream.state is state


def _widths(size: int, split: str) -> Iterator[int]:
    if split in ("whole", "1B", "7B"):
        width = size if split == "whole" else int(split[0])
        yield from (width for _ in range(0, size, width))
        return
    rng = Random(20261226)
    while size > 0:
        width = rng.randint(1, 3 + 5 * int(split[-1]))
        yield width
        size -= width


def _call(body: bytes, arguments: dict[str, object]) -> ParsedToolCall:
    (call,) = parse_tool_block_v2(body).calls
    assert json.loads(call.arguments_json) == arguments
    return ParsedToolCall("one", "t", call.arguments_json)


@pytest.mark.parametrize("split", ("whole", "1B", "7B", "rand1", "rand2", "rand3"))
@pytest.mark.parametrize(
    ("payloads", "code", "detail"),
    [
        pytest.param((_frame(_UTF8_BODY),), Code.OK, None, id="valid_utf8"),
        pytest.param((_frame(_DUP),), Code.DUPLICATE_KEY, None, id="dup_decoded_key"),
        pytest.param((_FRAME + b" prose",), Code.TRAILING_AFTER_JSON, "trailing_after_json", id="trailing_prose"),
        pytest.param((_frame(_BAD_ESCAPE), _frame(_BAD_ESCAPE.replace(rb"\x", rb"\'"))),
                     Code.INVALID_ESCAPE, None, id="invalid_escape"),
        pytest.param((_FRAME[:-1], _OPEN[:-1], _FRAME + _CLOSE[:-1], b" \n"), _ENVELOPE, "unclosed", id="unclosed"),
        pytest.param((_CLOSE, _FRAME + _CLOSE, _OPEN + _FRAME + _CLOSE),
                     _ENVELOPE, "unexpected_service_tag", id="unexpected_tag"),
        pytest.param((_frame(_BODY[:-1]),), _ENVELOPE, None, id="unsafe_truncated_brace"),
        pytest.param(tuple(map(_frame, (
            rb'{"name":"t","arguments":{"d":{"a":1,"\u0061":2}}}',
            rb'{"name":"t","arguments":{"d":[{"a":1,"\u0061":2}]}}', _STRING_DUP,
        ))), Code.DUPLICATE_KEY, None, id="unsafe_nested_dup"),
        pytest.param(tuple(map(_frame, (
            b'{"name":"t","arguments":{"a":{"b":{}}}}',
            b'{"name":"t","arguments":{"a":' + b"[" * 128 + b"0" + b"]" * 128 + b"}}",
        ))), Code.DEPTH_LIMIT_EXCEEDED, None, id="depth_exceeded"),
    ],
)
def test_clm05(payloads: tuple[bytes, ...], code: Code, detail: str | None, split: str) -> None:
    config = _DEPTH if code is Code.DEPTH_LIMIT_EXCEEDED else None
    for payload in payloads:
        calls: tuple[ParsedToolCall, ...] = ()
        if code is Code.OK:
            expected, calls = _OK, (_call(_UTF8_BODY, _UTF8_ARGS),)
        else:
            body = payload[len(_OPEN):-len(_CLOSE)]
            detail_class = parse_tool_block_v2(body, config).detail_class if detail is None else detail
            expected = _rejected(code, detail_class)
        _check_stream(payload, _widths(len(payload), split), expected, calls, config)


@pytest.mark.parametrize(
    ("bodies", "code", "detail"),
    [
        ((b'{"name":"t","arguments":{"x":1,}}', b'{"name":"t","arguments":{x:1}}',
          b'{"name":"t","arguments":{"x":"\x01"}}',
          *(b'{"name":"t","arguments":{"x":' + token + b"}}" for token in (b"NaN", b"Infinity", b"1e9999"))),
         Code.OTHER_SYNTAX, "other_syntax"),
        ((b'{"arguments":{}}', b'{"id":"one","arguments":{}}',
          b'{"name":"t","arguments":{},"tool":"t"}', b'{"name":"../x","arguments":{}}',
          b'{"name":"t","arguments":{},"tool":"u"}', b"[]", b'{"name":"t","arguments":{},"id":1}'),
         _ENVELOPE, "wrong_envelope_other"),
    ],
)
def test_rejected_bodies(bodies: tuple[bytes, ...], code: Code, detail: str) -> None:
    for body in bodies:
        payload = _frame(body)
        _check_stream(payload, (len(payload),), _rejected(code, detail))


@pytest.mark.parametrize("tail", (b"\xff", b"\xf0\x9f", "\ud800".encode("utf-8", "surrogatepass")))
def test_invalid_utf8(tail: bytes) -> None:
    _check_stream(_FRAME + tail, (len(_FRAME), *([1] * len(tail))), _rejected(Code.INVALID_UTF8, "invalid_utf8"))


def test_frame_byte_limit() -> None:
    cap = DEFAULT_MAX_FRAME_BYTES
    assert cap == 8_388_608
    exact = b" " * (cap - len(_FRAME)) + _FRAME
    overflow = _rejected(Code.TOOL_PAYLOAD_TOO_LARGE, "payload_too_large")
    _check_stream(exact, (cap,), _OK, (_FIRST,))
    _check_stream(exact + b" ", (cap, 1), overflow)
    start = _OPEN + b'{"name":"t","arguments":{"s":"'
    end = b'"}}' + _CLOSE
    room = cap + 1 - len(start) - len(end)
    payload = start + "é".encode() * (room // 2) + b"a" * (room % 2) + end
    assert len(payload.decode()) < cap and len(payload) == cap + 1
    split = len(start) + 1
    _check_stream(payload, (split, cap - split, 1), overflow)


def test_depth_boundary() -> None:
    body = b'{"id":"one","name":"t","arguments":{"a":{}}}'
    payload = _frame(body)
    _check_stream(payload, (len(payload),), _OK, (_call(body, {"a": {}}),), _DEPTH)


@pytest.mark.parametrize(("prefix", "body", "limit"), ((b"", _BODY, 3), (_FRAME, _BODY_TWO, 6)))
def test_key_limit(prefix: bytes, body: bytes, limit: int) -> None:
    config = ToolContractV2Config(max_keys=limit)
    calls = (_FIRST, _SECOND) if prefix else (_FIRST,)
    exact = prefix + _frame(body)
    _check_stream(exact, (len(exact),), _OK, calls, config)
    extra = body.replace(b'"arguments":{}', b'"arguments":{"a":1}')
    detail = parse_tool_block_v2(extra, config, key_budget=[limit - 3]).detail_class
    payload = prefix + _frame(extra)
    _check_stream(payload, (len(payload),), _rejected(_LIMIT, detail), config=config)


def test_call_limit() -> None:
    config = ToolContractV2Config(max_calls=2)
    exact = _FRAME + _frame(_BODY_TWO)
    _check_stream(exact, (len(exact),), _OK, (_FIRST, _SECOND), config)
    extra = _frame(_BODY.replace(b'"one"', b'"three"'))
    _check_stream(exact + extra, (len(exact), len(extra)), _rejected(_LIMIT, "calls_limit_exceeded"), config=config)


def test_atomic_reject() -> None:
    stream = ToolStreamV2()
    assert stream.feed(_FRAME) == ()
    assert stream.phase is ToolStreamPhase.OUTSIDE and stream.state.staged_calls == (_FIRST,)
    tail = _frame(_DUP)
    effects = stream.feed(tail)
    result = stream.result
    assert result is not None
    expected = _rejected(Code.DUPLICATE_KEY, parse_tool_block_v2(_DUP).detail_class)
    _assert_result(result, expected, (), len(_FRAME) + len(tail))
    assert effects == (StreamCompletedEffect(result),)
    assert stream.finish() == () and stream.state.staged_calls == ()
    _check_stream(b" prose", (6,), _rejected(_ENVELOPE, "wrong_envelope_other"))


def test_epoch_and_cancel() -> None:
    stream = ToolStreamV2(session_epoch=9)
    initial = stream.state
    assert stream.feed(_FRAME, epoch=8) == stream.finish(epoch=8) == ()
    assert stream.cancel(epoch=8) is None and stream.state is initial
    data = _FRAME + _OPEN + b'"\xf0'
    assert stream.feed(data, epoch=9) == ()
    assert stream.state.pending_utf8 == b"\xf0" and stream.state.staged_calls == (_FIRST,)
    assert stream.cancel() is None
    cancelled = stream.state
    assert stream.phase is ToolStreamPhase.CANCELLED and stream.total_bytes == len(data)
    assert (cancelled.pending_utf8, cancelled.outside_buf, cancelled.block_buf) == (b"", "", "")
    assert cancelled.staged_calls == () and stream.result is None
    assert stream.cancel(epoch=9) is None
    assert stream.feed(_FRAME) == stream.finish() == () and stream.state is cancelled


def test_parser_round_trip_and_rejection() -> None:
    parser = StrictToolCallParser()
    assert parser.parse_all(calls_to_markup((_FIRST, _SECOND))) == (_FIRST, _SECOND)
    for payload in (_frame(_DUP), _FRAME + b" prose", _frame(_BAD_ESCAPE)):
        assert parser.parse_all(payload.decode()) is None


@pytest.mark.parametrize("field_name", ("max_frame_bytes", "max_depth", "max_keys", "max_calls"))
@pytest.mark.parametrize("value", (True, 0, -1))
def test_invalid_config(field_name: str, value: int) -> None:
    with pytest.raises((TypeError, ValueError)):
        replace(ToolContractV2Config(), **{field_name: value})


def test_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOOL_CONTRACT_V2_FLAG, raising=False)
    assert is_tool_contract_v2_enabled() is False
    monkeypatch.setenv(TOOL_CONTRACT_V2_FLAG, "1")
    assert is_tool_contract_v2_enabled() is True
    config = read_tool_contract_v2_config({"BRIDGE_TOOL_CONTRACT_V2_MAX_FRAME_BYTES": "128"})
    assert config == ToolContractV2Config(max_frame_bytes=128)


@pytest.mark.parametrize("size", (65_536, 8_388_608))
def test_last_byte_decision_p95(size: int) -> None:
    inside = 65_536 - len(_FRAME)
    payload = b" " * (size - 65_536) + _frame(b" " * inside + _BODY)
    prefix, last = payload[:-1], payload[-1:]
    expected = (EmitToolCallEffect(_FIRST), StreamCompletedEffect(accept_result((_FIRST,), byte_length=size)))
    samples: list[float] = []
    for _ in range(20):
        stream = ToolStreamV2()
        assert stream.feed(prefix) == ()
        assert stream.phase is ToolStreamPhase.IN_BLOCK
        start = perf_counter()
        closing = stream.feed(last)
        effects = stream.finish()
        samples.append(perf_counter() - start)
        assert closing == () and effects == expected
    assert sorted(samples)[18] <= 0.050
