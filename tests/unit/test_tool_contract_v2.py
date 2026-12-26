"""Contract, framing, atomicity, resource bounds, and latency regression tests."""
from __future__ import annotations

import re
import tracemalloc
from importlib import import_module
from pathlib import Path
from random import Random
from time import monotonic
from typing import Any

import pytest

from core import strict_tool_stream_v2 as stream
from core import tool_contract_v2 as v2
from core.tool_contract_v2 import ToolContractCode as Code
from core.tool_contract_v2 import ToolContractDetail as Detail
from core.transport_failure_contracts import ParsedToolCall


def _frame(body: str) -> bytes:
    return (v2.OPEN_TAG + body + v2.CLOSE_TAG).encode()


def _body(arguments: str) -> str:
    return '{"id":"c","name":"read","arguments":' + arguments + '}'


_ARGS, _DEFAULT = '{"x":"é😀"}', v2.ToolContractV2Config()
_BODY, _DUP, _CALL = _body(_ARGS), _body(r'{"x":1,"\u0078":2}'), ParsedToolCall("c", "read", _ARGS)
_FRAME, _SPLITS = _frame(_BODY), ("whole", "1B", "7B", "rand1", "rand2", "rand3")


def _run(raw: bytes, split: str, cfg: v2.ToolContractV2Config = _DEFAULT) -> v2.ToolContractResult:
    reader = stream.ToolStreamV2(cfg)
    effects: list[stream.ToolStreamEffect] = []
    rng = Random(int(split[-1]) if split.startswith("rand") else 0)
    fixed = {"whole": len(raw), "1B": 1, "7B": 7}.get(split)
    pos = 0
    while pos < len(raw):
        size = fixed or rng.randint(1, 23)
        effects.extend(reader.feed(raw[pos:pos + size]))
        pos += size
    effects.extend(reader.finish())
    result = reader.result
    assert result is not None and (result.ok or not result.calls)
    assert effects == [*(stream.EmitToolCallEffect(c) for c in result.calls), stream.StreamCompletedEffect(result)]
    return result


def _parity(raw: bytes, detail: Detail, cfg: v2.ToolContractV2Config = _DEFAULT, splits: tuple[str, ...] = _SPLITS) -> v2.ToolContractResult:
    expected = v2.parse_tool_calls_v2(raw, cfg)
    assert expected.detail_class is detail
    assert expected.verdict is (v2.ContractVerdict.ACCEPT if detail is Detail.OK else v2.ContractVerdict.REJECT)
    for split in splits:
        assert _run(raw, split, cfg) == expected, split
    return expected


@pytest.mark.parametrize(
    ("raw", "code", "detail"),
    [
        (_FRAME, Code.OK, Detail.OK),
        (_frame(_DUP), Code.DUPLICATE_KEY, Detail.DUPLICATE_KEY),
        (_frame(_BODY + " prose"), Code.TRAILING_AFTER_JSON, Detail.TRAILING_AFTER_JSON),
        (_frame(_body(r'{"x":"\q"}')), Code.INVALID_ESCAPE, Detail.INVALID_ESCAPE),
        (_FRAME[:-1], Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.UNCLOSED),
        (v2.OPEN_TAG.encode() * 2, Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.UNEXPECTED_SERVICE_TAG),
        (_frame(_BODY[:-1]), Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.UNCLOSED),
        (_frame(_body('{"a":{"b":1,"b":2}}')), Code.DUPLICATE_KEY, Detail.DUPLICATE_KEY),
        (_frame(_body('{"x":' + '[' * 33 + '0' + ']' * 33 + '}')), Code.DEPTH_LIMIT_EXCEEDED,
         Detail.DEPTH_LIMIT_EXCEEDED),
    ],
    ids=("valid_utf8", "dup_decoded_key", "trailing_prose", "invalid_escape", "unclosed", "unexpected_tag",
         "unsafe_truncated_brace", "unsafe_nested_dup", "depth_exceeded"),
)
def test_clm_05(raw: bytes, code: Code, detail: Detail) -> None:
    result = _parity(raw, detail)
    assert result.code is code
    assert result.calls == ((_CALL,) if code is Code.OK else ())


@pytest.mark.parametrize(
    ("raw", "limit", "code", "detail"),
    [(b"prose" + b" " * 100, 16, Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.WRONG_ENVELOPE_OTHER),
     (b"prose\xff", 128, Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.WRONG_ENVELOPE_OTHER),
     (_frame(_DUP) + b"\xff", 128, Code.DUPLICATE_KEY, Detail.DUPLICATE_KEY)],
)
def test_first_defect(raw: bytes, limit: int, code: Code, detail: Detail) -> None:
    cfg = v2.ToolContractV2Config(max_frame_bytes=limit)
    results = [_run(raw, split, cfg) for split in _SPLITS[:4]]
    assert all(result == results[0] for result in results)
    assert not results[0].ok and results[0].code is code and results[0].detail_class is detail
    dup_end = len(v2.OPEN_TAG) + _DUP.index(r'"\u0078"') + len(r'"\u0078"')
    assert results[0].byte_length == (dup_end if code is Code.DUPLICATE_KEY else 1)


@pytest.mark.parametrize(
    ("raw", "detail"),
    [(v2.OPEN_TAG[:-1].encode(), Detail.UNCLOSED),
     (_FRAME + v2.CLOSE_TAG[:-1].encode(), Detail.UNCLOSED),
     (b"<tool_callx", Detail.UNEXPECTED_SERVICE_TAG), (b"prose </tool_call>", Detail.WRONG_ENVELOPE_OTHER),
     (b"</tool_call>", Detail.UNEXPECTED_SERVICE_TAG)],
)
def test_outside_framing(raw: bytes, detail: Detail) -> None:
    assert not _parity(raw, detail).tool_dispatch_allowed


def test_calls_limit_precedes_second_body() -> None:
    cfg = v2.ToolContractV2Config(max_calls=1)
    result = _parity(_FRAME + _frame(_DUP), Detail.CALLS_LIMIT_EXCEEDED, cfg)
    assert result.code is Code.KEYS_LIMIT_EXCEEDED and result.byte_length == len(_FRAME) + len(v2.OPEN_TAG)
    assert stream.ToolStreamV2(cfg).feed(_FRAME + v2.OPEN_TAG.encode()) == (stream.StreamCompletedEffect(result),)


@pytest.mark.parametrize("ws", [b"\x0b", b"\x0c", "\u00a0".encode()])
def test_non_json_whitespace(ws: bytes) -> None:
    for raw in (ws + _FRAME, _FRAME + ws + _FRAME, _FRAME + ws):
        detail = Detail.WRONG_ENVELOPE_OTHER if raw.startswith(ws) else Detail.TRAILING_AFTER_JSON
        assert not _parity(raw, detail, splits=_SPLITS[:2]).calls


@pytest.mark.parametrize("args", ['{"name":"report.md"}', '{"name":1}'])
def test_optional_conflict_guard(args: str) -> None:
    raw = _frame(_body(args))
    assert _parity(raw, Detail.OK).calls == (ParsedToolCall("c", "read", args),)
    assert not _parity(raw, Detail.WRONG_ENVELOPE_OTHER, v2.ToolContractV2Config(conflict_guard_enabled=True)).ok


def _legacy_symbol(name: str) -> Any:
    pattern = re.compile(rf"^(?:class|def) {re.escape(name)}\b", re.MULTILINE)
    for source in sorted(Path(v2.__file__).parent.glob("*.py")):
        if pattern.search(source.read_text(encoding="utf-8")):
            return getattr(import_module(f"core.{source.stem}"), name)
    raise AssertionError(f"Missing legacy API {name}")


@pytest.mark.parametrize("flag", [None, "0", "1"])
def test_legacy_flag(monkeypatch: pytest.MonkeyPatch, flag: str | None) -> None:
    if flag is None:
        monkeypatch.delenv(v2.TOOL_CONTRACT_V2_FLAG, raising=False)
    else:
        monkeypatch.setenv(v2.TOOL_CONTRACT_V2_FLAG, flag)
    assert v2.is_tool_contract_v2_enabled() is (flag == "1")
    parser = _legacy_symbol("StrictToolCallParser")()
    simple = _body("{}")
    cases = [(simple.replace('"c"', '1'), ParsedToolCall("", "read", "{}")),
             (simple[:-1] + ',"tool":"extra"}', ParsedToolCall("c", "read", "{}")),
             (simple.replace("read", "a/b"), ParsedToolCall("c", "a/b", "{}"))]
    for body, expected in cases:
        try:
            calls = tuple(parser.parse_all(_frame(body).decode()) or ())
        except ValueError:
            calls = ()
        assert calls == (() if flag == "1" else (expected,))
    call = ParsedToolCall("c", "read", '{"name":"report.md"}')
    assert tuple(parser.parse_all(_frame(_body(call.arguments_json)).decode())) == (call,)
    assert tuple(parser.parse_all(_legacy_symbol("calls_to_markup")([call]))) == (call,)


def _sized(size: int, unit: str) -> str:
    count, pad = divmod(size - len(_frame(_body('{"x":""}'))), len(unit.encode()))
    return _frame(_body('{"x":"' + unit * count + 'a' * pad + '"}')).decode()


def test_linear_accumulation() -> None:
    raw = _sized(1 << 20, "a").encode()
    reader = stream.ToolStreamV2(_DEFAULT)
    start = monotonic()
    for pos in range(0, len(raw), 1024):
        reader.feed(raw[pos:pos + 1024])
    reader.finish()
    assert monotonic() - start < 1.0
    assert reader.phase is stream.ToolStreamPhase.ACCEPTED and reader.result is not None and reader.result.ok


@pytest.mark.parametrize("binary", [True, False])
def test_bounded_utf8(binary: bool) -> None:
    text = _sized(8_388_608, "é")
    exact = v2.parse_tool_calls_v2(text.encode() if binary else text, _DEFAULT)
    assert exact.ok and exact.detail_class is Detail.OK and exact.byte_length == 8_388_608
    over = text + " "
    result = v2.parse_tool_calls_v2(over.encode() if binary else over, _DEFAULT)
    assert result.code is Code.TOOL_PAYLOAD_TOO_LARGE and result.detail_class is Detail.PAYLOAD_TOO_LARGE
    assert result.byte_length == 8_388_609


def test_oversized_unicode_allocation() -> None:
    text = v2.OPEN_TAG + '{"x":"' + "é" * 5_000_000
    cfg = v2.ToolContractV2Config(max_frame_bytes=1024)
    tracemalloc.start()
    try:
        result = v2.parse_tool_calls_v2(text, cfg)
        assert tracemalloc.get_traced_memory()[1] < 256 * 1024
    finally:
        tracemalloc.stop()
    assert result.code is Code.TOOL_PAYLOAD_TOO_LARGE and result.detail_class is Detail.PAYLOAD_TOO_LARGE


def test_accept_cleanup() -> None:
    reader = stream.ToolStreamV2(_DEFAULT)
    assert reader.feed(b" \t" + _FRAME + b"\r\n") == ()
    reader.finish()
    state = reader.state
    assert state.phase is stream.ToolStreamPhase.ACCEPTED and state.staged_calls == (_CALL,)
    assert state.outside_buf == state.pending_tag == "" and state.pending_utf8 == b"" and state.block_chunks is None
    assert state.in_string is False and state.escaped is False


def test_epoch_cancel_and_atomic_rejection() -> None:
    reader = stream.ToolStreamV2(_DEFAULT, session_epoch=7)
    assert reader.feed(b"bad", epoch=1) == reader.finish(epoch=1) == reader.cancel(epoch=1) == ()
    assert reader.total_bytes == 0 and reader.feed(_FRAME + v2.OPEN_TAG.encode() + b'"x') == ()
    assert reader.cancel(epoch=7) == () and reader.phase is stream.ToolStreamPhase.CANCELLED
    assert not reader.state.staged_calls and reader.state.block_chunks is None and not reader.state.in_string
    assert reader.feed(_FRAME) == reader.finish() == () and reader.result is None
    assert not _parity(_FRAME + _frame(_DUP), Detail.DUPLICATE_KEY).calls


def test_depth_and_shared_key_budget() -> None:
    assert _parity(_FRAME, Detail.OK, v2.ToolContractV2Config(max_depth=2)).calls == (_CALL,)
    _parity(_frame(_body('{"x":[]}')), Detail.DEPTH_LIMIT_EXCEEDED, v2.ToolContractV2Config(max_depth=2))
    _parity(_FRAME * 2, Detail.KEYS_LIMIT_EXCEEDED, v2.ToolContractV2Config(max_keys=7))
    assert _parity(_FRAME * 2, Detail.OK, v2.ToolContractV2Config(max_keys=8)).calls == (_CALL, _CALL)
    pytest.raises(ValueError, v2.ToolContractV2Config, max_frame_bytes=True)


@pytest.mark.parametrize("args", ['{"x":NaN}', '{"x":Infinity}', '{"x":1e9999}', '{"x":1,}', '{x:1}', '{"x":"\x01"}'])
def test_invalid_json(args: str) -> None:
    assert _parity(_frame(_body(args)), Detail.OTHER_SYNTAX).code is Code.OTHER_SYNTAX


def test_string_escapes() -> None:
    for args in (r'{"x":"\\"}', r'{"x":"\n"}', r'{"x":"\\\" </tool_call> "}', r'{"x":"\" </tool_call> "}'):
        assert _parity(_frame(_body(args)), Detail.OK).calls == (ParsedToolCall("c", "read", args),)
    assert _parity(_frame(_body('{"x":"' + 'a' * 4100 + r'\"' + '"}')), Detail.OK).ok
    assert v2.parse_tool_block_v2(b'{"name":"t","arguments":{"x":"\xff"}}').byte_length == 31
    assert v2.parse_tool_block_v2("é" * 2048, v2.ToolContractV2Config(max_frame_bytes=4096)).detail_class is Detail.OTHER_SYNTAX
    assert not v2.ToolContractResult(v2.ContractVerdict.ACCEPT, Code.OTHER_SYNTAX, Detail.OTHER_SYNTAX, 0).ok
    assert not v2.ToolContractResult(v2.ContractVerdict.ACCEPT, Code.OK, Detail.OK, 0, ()).tool_dispatch_allowed
    parser = import_module("core.strict_tool_call_parser").StrictToolCallParser()
    assert parser.parse_all('<tool_call>{"name":" ","arguments":{}}</tool_call>') is None
    for args in (r'{"x":"\z"}', r'{"x":"\u12xz"}'):
        assert _parity(_frame(_body(args)), Detail.INVALID_ESCAPE).code is Code.INVALID_ESCAPE


def test_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    assert v2.read_tool_contract_v2_config({}) == _DEFAULT and not _DEFAULT.conflict_guard_enabled
    cfg = v2.ToolContractV2Config(max_calls=1)
    monkeypatch.setattr(v2.ToolContractV2Config, "from_env", classmethod(lambda cls: cfg))
    assert stream.ToolStreamV2().state.config == cfg and stream.ToolStreamV2(_DEFAULT).state.config == _DEFAULT


def test_utf8_offsets_and_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    for tail in (b"\xff", b"\xf0\x9f\x98", b"\xf0\x9f\x98x"):
        assert _parity(_FRAME + tail, Detail.INVALID_UTF8).byte_length == len(_FRAME + tail)
    assert stream.ToolStreamV2().feed(_FRAME + b"\xff") and v2.parse_tool_block_v2(_BODY).calls == (_CALL,)
    cfg = v2.ToolContractV2Config(max_frame_bytes=16)
    pytest.raises(ValueError, v2.parse_block_with_budget, _BODY, cfg, keys_used=-1)
    pytest.raises(ValueError, v2.ToolContractV2Config, max_depth=v2.MAX_SUPPORTED_DEPTH + 1)
    assert v2.parse_block_with_budget("a" * 20, cfg)[0].detail_class is Detail.PAYLOAD_TOO_LARGE
    for split in _SPLITS:
        assert (res := _run(b" " * 17, split, cfg)).detail_class is Detail.PAYLOAD_TOO_LARGE and res.byte_length == 17
    assert _parity(_frame(_body('{"a":true,"b":false,"c":null}')), Detail.OK).ok
    assert _parity(_frame(_body('{"a":trux}')), Detail.OTHER_SYNTAX).code is Code.OTHER_SYNTAX
    prefix = '{"x":"' + "a" * 4100
    assert _parity(_frame(_body(prefix + r'\\"}')), Detail.OK).ok
    assert _parity(_frame(_body(prefix + '\x01"}')), Detail.OTHER_SYNTAX).code is Code.OTHER_SYNTAX
    assert _parity(b'<tool_call>\\"</tool_call>', Detail.UNCLOSED).byte_length == 25
    dup = b'{"name":"read","arguments":"{\\"x\\":1,\\"x\\":2}","id":"ok"}'
    assert (v2.parse_tool_block_v2(dup).byte_length, _parity(_frame('""'), Detail.WRONG_ENVELOPE_OTHER).ok) == (42, False)
    assert _parity(_frame(dup.decode()), Detail.DUPLICATE_KEY).byte_length == 53
    assert _parity(_frame(_body('{"x":' + '9' * 400 + '}')), Detail.OK).ok
    for raw, c in ((b"prose" + b" " * 100, cfg), (b"prose\xff", _DEFAULT), (_frame(_DUP) + b"\xff", _DEFAULT)):
        assert _run(raw, "whole", c) == v2.parse_tool_calls_v2(raw, c)
    s = stream.ToolStreamV2()
    for i in range(5001):
        s.feed(v2.OPEN_TAG.encode() if i == 0 else b"x")
    assert (chunks := s.state.block_chunks) is not None and chunks.prev is not None and chunks.prev.prev is None
    monkeypatch.setenv(v2.TOOL_CONTRACT_V2_FLAG, "1")
    assert import_module("core.strict_tool_call_parser").StrictToolCallParser().parse_all(123) is None


@pytest.mark.parametrize("size", [64 * 1024, 8 * 1024 * 1024])
def test_last_byte_decision_p95(size: int) -> None:
    args = '{"x":"' + "😀" * (size // 4) + '"}'
    raw = _frame(_body(args))
    cfg = v2.ToolContractV2Config(max_frame_bytes=len(raw))
    prefix, last = raw[:-1], raw[-1:]
    samples: list[float] = []
    for _ in range(20):
        reader = stream.ToolStreamV2(cfg)
        assert reader.feed(prefix) == ()
        start = monotonic()
        reader.feed(last)
        reader.finish()
        samples.append(monotonic() - start)
        assert reader.result is not None and reader.result.detail_class is Detail.OK
        assert reader.result.calls == (ParsedToolCall("c", "read", args),)
    assert sorted(samples)[18] <= 0.050
