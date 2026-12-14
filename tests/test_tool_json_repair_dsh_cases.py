"""Регрессии ремонта мусора после arguments без изменения JSON-строк."""

from __future__ import annotations

import json

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, ToolCallParser, _parse_tool_call_blocks

_ARGS = {"literal": "_wave3b_prepared_review", "path": "skils"}
_CALL = {"name": "grep", "arguments": _ARGS}
_PREFIX = '{"name":"grep","arguments":' + json.dumps(_ARGS)


def _parser(*, repair: bool = True) -> tuple[ToolCallParser, list[dict], list[str]]:
    calls: list[dict] = []
    content: list[str] = []
    parser = ToolCallParser(content.append, calls.append, strict_live=True)
    parser.configure_json_repair(repair)
    return parser, calls, content


def _feed(parser: ToolCallParser, text: str, size: int | None) -> None:
    for chunk in ([text] if size is None else list(text)):
        parser.feed(chunk)
    parser.finish()


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("suffix", [" ग}", " extra}", "\n лишнее\n}", "} ग", "}\nextra"])
def test_dsh_trailing_noise_recovered(suffix: str, size: int | None) -> None:
    parser, calls, content = _parser()
    _feed(parser, "<tool_call>" + _PREFIX + suffix + "</tool_call>", size)
    assert calls == [_CALL]
    assert content == []


def test_exact_dsh_incident() -> None:
    parser, calls, content = _parser()
    parser.feed(
        '<tool_call>{"name":"grep","arguments":{"literal":"_wave3b_prepared_review",'
        '"path":"skils"} ग}</tool_call>'
    )
    parser.finish()
    assert calls == [_CALL]
    assert content == []


@pytest.mark.parametrize("suffix", ["}", " extra}", "} ग"])
@pytest.mark.parametrize("size", [None, 1])
def test_string_literals_preserved(suffix: str, size: int | None) -> None:
    arguments = {"literal": 'end}}>marker \\ " ग extra', "path": "skils"}
    prefix = '{"name":"grep","arguments":' + json.dumps(arguments)
    parser, calls, _ = _parser()
    _feed(parser, "<tool_call>" + prefix + suffix + "</tool_call>", size)
    assert calls == [{"name": "grep", "arguments": arguments}]


@pytest.mark.parametrize("size", [None, 1])
def test_markdown_quote_is_text(size: int | None) -> None:
    text = "```json\n<tool_call>" + _PREFIX + "}</tool_call>\n```"
    parser, calls, content = _parser()
    _feed(parser, text, size)
    assert calls == []
    assert "".join(content) == text


@pytest.mark.parametrize("size", [None, 1])
def test_irrecoverable_json_refused(size: int | None) -> None:
    parser, calls, _ = _parser()
    with pytest.raises(LiveParserError):
        _feed(parser, '<tool_call>{"name":"grep","arguments":{"literal": BROKEN</tool_call>', size)
    assert calls == []


@pytest.mark.parametrize("size", [None, 1])
def test_tenth_broken_member_rejects_entire_batch(size: int | None) -> None:
    inner = (json.dumps(_CALL) + "<tool_call>") * 9
    inner += '{"name":"grep","arguments":{"literal": BROKEN'
    assert _parse_tool_call_blocks(inner, json_repair_enabled=True) is None
    parser, calls, content = _parser()
    with pytest.raises(LiveParserError):
        _feed(parser, "<tool_call>" + inner + "</tool_call>", size)
    assert calls == []
    assert content == []


@pytest.mark.parametrize("suffix", [" extra}", "} ग"])
def test_disabled_repair_refuses_noise(suffix: str) -> None:
    parser, calls, _ = _parser(repair=False)
    with pytest.raises(LiveParserError):
        _feed(parser, "<tool_call>" + _PREFIX + suffix + "</tool_call>", None)
    assert calls == []


@pytest.mark.parametrize("suffix", [' extra,"other":1}', '} {"name":"other"}', '} true', '} null', '} 42', '} [1]', ' extra}}'])
def test_structural_or_json_tail_refused(suffix: str) -> None:
    with pytest.raises(ValueError):
        loads_tolerant_json(_PREFIX + suffix, json_repair_enabled=True)
