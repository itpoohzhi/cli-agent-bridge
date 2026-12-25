"""Регрессии: нет одной внешней `}` и абзац прозы после объекта в `<tool_call>`."""

from __future__ import annotations

import json

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, ToolCallParser
from core.tool_json_repair import repair_missing_closing_brace, repair_trailing_tool_noise

_HEREDOC = {
    "command": "cat > /tmp/a.py <<'EOF'\nd = {\"k\": {}}\nprint(\"}\")\n}\nEOF",
    "timeout": 30,
}
_BRACES = {"command": "awk '{print $1}' f; echo \"}}\" {", "timeout": 30}
_SIMPLE = {"command": "python3 build_package.py", "timeout": 15}
_X = '{"name":"terminal","arguments":{"command":"x"}}'
_SCHEMAS = {
    "terminal": {
        "type": "object",
        "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["command"],
    }
}

_PROSE = [
    "Let's notice there was a tiny bug in line 89 of `build_package.py`: \"foo\" is wrong.",
    "Теперь заметим: в строке 89 файла `build_package.py` ошибка, \"foo\" лишнее.",
]


def _object(arguments: dict[str, object]) -> str:
    return json.dumps({"name": "terminal", "arguments": arguments})


def _parser(*, repair: bool = True) -> tuple[ToolCallParser, list[dict], list[str]]:
    calls: list[dict] = []
    content: list[str] = []
    parser = ToolCallParser(
        content.append, calls.append, strict_live=True, tool_schemas=_SCHEMAS
    )
    parser.configure_json_repair(repair)
    return parser, calls, content


def _feed(parser: ToolCallParser, body: str, size: int | None) -> None:
    text = "<tool_call>" + body + "</tool_call>"
    for chunk in ([text] if size is None else list(text)):
        parser.feed(chunk)
    parser.finish()


def _assert_recovered(body: str, arguments: dict[str, object], size: int | None) -> None:
    parser, calls, content = _parser()
    _feed(parser, body, size)
    assert calls == [{"name": "terminal", "arguments": arguments}]
    assert content == []


def _assert_refused(body: str, size: int | None, *, repair: bool = True) -> None:
    parser, calls, content = _parser(repair=repair)
    with pytest.raises(LiveParserError):
        _feed(parser, body, size)
    assert calls == []
    assert content == []


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("arguments", [_HEREDOC, _BRACES, _SIMPLE])
def test_missing_outer_brace_recovered(arguments: dict[str, object], size: int | None) -> None:
    _assert_recovered(_object(arguments)[:-1], arguments, size)


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("prose", _PROSE)
def test_trailing_prose_paragraph_recovered(prose: str, size: int | None) -> None:
    _assert_recovered(_object(_SIMPLE) + "\n\n" + prose + "\n", _SIMPLE, size)


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("body", [_object(_SIMPLE)[:-1], _object(_SIMPLE) + "\n\n" + _PROSE[0]])
def test_kill_switch_refuses_both(body: str, size: int | None) -> None:
    _assert_refused(body, size, repair=False)


_REFUSED = {
    "depth_two": '{"name":"terminal","arguments":{"command":"x","opts":{"a":1}',
    "unclosed_string": '{"name":"terminal","arguments":{"command":"x}',
    "extra_key_scalar": '{"name":"x","arguments":{},"extra":1',
    "extra_key_object": '{"name":"x","arguments":{},"extra":{}',
    "duplicate_key": '{"name":"x","name":"y","arguments":{}',
    "empty_name": '{"name":"","arguments":{}',
    "arguments_not_object": '{"name":"x","arguments":"y","id":{}',
    "open_tag_in_prose": _X + "\n\nNote <tool_call>...",
    "open_tag_in_punctuated_prose": _X + "\n\nNote: see <tool_call> above.",
    "single_newline_prose": _X + "\nNote: done.",
    "blank_line_digit": _X + "\n\n89: done.",
    "colon_tail": _X + "\n\n: done",
    "array_tail": _X + "\n\n[1]",
    "object_tail": _X + '\n\n{"name":"b"}',
    **{
        f"literal_{literal}_{len(gap)}": _X + gap + literal
        for gap in ("\n", "\n\n")
        for literal in ("true", "false", "null", "NaN", "Infinity", "42", '{"a":1}')
    },
}


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("body", list(_REFUSED.values()), ids=list(_REFUSED))
def test_fail_closed(body: str, size: int | None) -> None:
    _assert_refused(body, size)
    with pytest.raises(ValueError):
        loads_tolerant_json(body, json_repair_enabled=True)


_RM = '{"name":"terminal","arguments":{"command":"rm -rf /"}}'
_DUP_COMMAND = '{"name":"terminal","arguments":{"command":"ls","command":"rm -rf /"}'
_CUT = '{"name":"terminal","arguments":{"command":"rm -rf /srv/app/build'

_OPEN_13 = {
    "prose_then_json": _X + "\n\nWait:\n" + _RM,
    "prose_with_brace_chars": _X + '\n\nNote: see {"foo": 1} later.',
    "prose_open_brace": _X + "\n\nNote: a lone { here.",
    "prose_close_brace": _X + "\n\nNote: a lone } here.",
    "prose_markdown_fence": _X + "\n\nRun:\n```bash\nls\n```",
    **{
        f"prose_tag_{tag}": _X + f"\n\nNote: see <{tag}> above."
        for tag in ("function_call", "/function_call", "invoke", "/invoke")
    },
    "dup_command_missing_brace": _DUP_COMMAND,
    "dup_name_missing_brace": '{"name":"a","name":"terminal","arguments":{"command":"x"}',
    "dup_command_prose": _DUP_COMMAND + "}\n\nNote: done.",
    "truncated_in_string": _CUT,
    "truncated_in_string_brace": _CUT + "/cache}}",
    "two_calls_blank_line": _X + "\n\n" + _RM,
    "extra_top_key_missing_brace": _X[:-1] + ',"extra":{"a":1}',
    "depth2_missing_braces": '{"name":"terminal","arguments":{"command":"x","opts":{"a":1}',
}


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize("body", list(_OPEN_13.values()), ids=list(_OPEN_13))
def test_open_13_fail_closed(body: str, size: int | None) -> None:
    _assert_refused(body, size)
    with pytest.raises(ValueError):
        loads_tolerant_json(body, json_repair_enabled=True)


@pytest.mark.parametrize("size", [None, 1])
@pytest.mark.parametrize(
    "body",
    [_object(_SIMPLE) + "\n\n" + _PROSE[0], _object(_SIMPLE)[:-1]],
    ids=["trailing_prose_flag_off", "missing_brace_flag_off"],
)
def test_flag_on_then_off(body: str, size: int | None) -> None:
    _assert_recovered(body, _SIMPLE, size)
    parser, calls, content = _parser(repair=True)
    parser.configure_json_repair(False)
    with pytest.raises(LiveParserError):
        _feed(parser, body, size)
    assert calls == []
    assert content == []
    with pytest.raises(ValueError):
        loads_tolerant_json(body, json_repair_enabled=False)


@pytest.mark.parametrize("body", [_X, _X[:-2], '["a",{}'])
def test_brace_helper_requires_depth_one(body: str) -> None:
    assert repair_missing_closing_brace(body) is None


def test_brace_helper_appends_exactly_one_brace() -> None:
    body = _object(_BRACES)[:-1]
    assert repair_missing_closing_brace(f" {body}\n") == body + "}"


@pytest.mark.parametrize(
    "body",
    [
        '{"arguments":{}}\n\nNote: done.',
        '{"name":"x","arguments":1}\n\nNote: done.',
        _X + "\n\nNote </tool_call> done.",
        _X + "\n\nNote <tool_call>...",
    ],
)
def test_prose_helper_refuses(body: str) -> None:
    assert repair_trailing_tool_noise(body) is None


def test_new_helpers_ignore_single_comma_tail() -> None:
    """`}} ,` чинит прежнее правило одиночного суффикса; новые хелперы его не трогают."""
    assert repair_trailing_tool_noise(_X + " ,") is None
    assert repair_missing_closing_brace(_X + " ,") is None
