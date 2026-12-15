"""Live malformed-tail incidents: strict recovery and UTF-8 chunk invariance."""

from __future__ import annotations

import codecs
import json
from dataclasses import dataclass
from typing import Any

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, StreamNormalizer, ToolCallParser
from core.tool_post_call_policy import PostCallPolicy
from core.tool_trailing_semicolon_repair import strip_single_trailing_suffix

_OPEN = "<tool_call>"
_CLOSE = "</tool_call>"
_SIZES = [None, 1, 7, 17, 64]


@pytest.mark.parametrize("json_repair_enabled", [False, True])
@pytest.mark.parametrize(
    "text,expected",
    [('"{}"', "{}"), ('"{\\"a\\":1}"', '{"a":1}'), ('"foo},"', "foo},")],
)
def test_valid_json_strings_preserved(
    text: str, expected: str, json_repair_enabled: bool
) -> None:
    assert loads_tolerant_json(text, json_repair_enabled=json_repair_enabled) == expected


@dataclass(frozen=True)
class Invocation:
    name: str
    arguments_json: str


def _call(name: str, arguments_json: str) -> Invocation:
    return Invocation(
        name, json.dumps(json.loads(arguments_json), ensure_ascii=False, sort_keys=True)
    )


_BASH = _call("bash", '{"command":"printf проверка","description":"Проверить файлы"}')
_READ = _call("read", '{"file_path":"/tmp/пример.txt","offset":1,"limit":5}')
_TODO = _call(
    "todo_write", '{"todos":[{"content":"Проверить результат","status":"pending"}]}'
)


def _inner(call: Invocation) -> str:
    return (
        '{"name":' + json.dumps(call.name) + ',"arguments":' + call.arguments_json + "}"
    )


def _block(call: Invocation, suffix: str = "", *, closed: bool = True) -> str:
    return _OPEN + _inner(call) + suffix + (_CLOSE if closed else "")


def _run(
    raw: str,
    size: int | None,
    standalone: bool,
    *,
    repair: bool = True,
    schemas: dict[str, Any] | None = None,
) -> list[Invocation]:
    calls: list[dict[str, Any]] = []
    normalizer: StreamNormalizer | None = None
    if standalone:
        parser = ToolCallParser(
            lambda _text: None, calls.append, strict_live=True, tool_schemas=schemas
        )
        parser.configure_json_repair(repair)
        feed, finish = parser.feed, parser.finish
    else:
        normalizer = StreamNormalizer(strict_live=True, tool_schemas=schemas)
        normalizer.configure_post_call_policy(
            PostCallPolicy(json_repair_enabled=repair, cutoff_enabled=True)
        )
        feed, finish = normalizer.feed_text, normalizer.finish
    encoded = raw.encode("utf-8")
    decoder = codecs.getincrementaldecoder("utf-8")()
    step = size or len(encoded)
    for pos in range(0, len(encoded), step):
        feed(decoder.decode(encoded[pos : pos + step]))
    feed(decoder.decode(b"", final=True))
    finish()
    if normalizer is not None:
        calls = normalizer.tool_calls
    return [
        Invocation(
            str(call["name"]),
            json.dumps(call["arguments"], ensure_ascii=False, sort_keys=True),
        )
        for call in calls
    ]


@pytest.mark.parametrize("suffix", ["/", ',"', ""])
def test_strip_leading_whitespace_tool_suffix(suffix: str) -> None:
    body = '{"name":"bash","arguments":{"command":"ls"}}'
    assert strip_single_trailing_suffix("\n  " + body + suffix) == (
        body if suffix else None
    )


@pytest.mark.parametrize("standalone", [False, True], ids=["normalizer", "parser"])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("closed", [False, True], ids=["eof", "closed"])
@pytest.mark.parametrize("suffix", ["/", ',"', ""])
def test_leading_whitespace_tool_recovery(
    size: int | None, standalone: bool, closed: bool, suffix: str
) -> None:
    body = '\n  {"name":"bash","arguments":{"command":"ls"}}'
    raw = _OPEN + body + suffix + (_CLOSE if closed else "")
    assert _run(raw, size, standalone) == [_call("bash", '{"command":"ls"}')]


@pytest.mark.parametrize("standalone", [False, True], ids=["normalizer", "parser"])
@pytest.mark.parametrize("size", _SIZES, ids=["whole", "1B", "7B", "17B", "64B"])
@pytest.mark.parametrize("suffix", [',"', ', \t"', ",", "/"])
@pytest.mark.parametrize("multi", [False, True])
def test_live_tail_incidents(
    size: int | None, standalone: bool, suffix: str, multi: bool
) -> None:
    # da352dad step 34: bash artifact, followed by read and todo_write.
    expected = [_BASH, _READ, _TODO] if multi else [_BASH]
    raw = _block(_BASH, suffix) + (
        "\n" + _block(_READ) + "\n" + _block(_TODO) if multi else ""
    )
    assert _run(raw, size, standalone) == expected


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize(
    "call,suffix",
    [
        (_READ, "/"),
        (_call("write", '{"file_path":"/tmp/пример.txt","content":"Строка\\n"}'), ","),
    ],
)
def test_read_and_write_incidents(
    size: int | None,
    standalone: bool,
    multi: bool,
    call: Invocation,
    suffix: str,
) -> None:
    raw = _block(call, suffix) + ("\n" + _block(_TODO) if multi else "")
    assert _run(raw, size, standalone) == ([call, _TODO] if multi else [call])


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("suffix", ["", '"', ";", ",", ',"', ', \t"', "/"])
def test_live_complete_object_at_eof(
    size: int | None, standalone: bool, suffix: str
) -> None:
    # c6d3f54d step 10: complete bash JSON, only closing tag missing.
    assert _run(_block(_BASH, suffix, closed=False), size, standalone) == [_BASH]


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize(
    "suffix,closed", [(',"', True), (",", True), ("/", True), ("", False)]
)
def test_disabled_repair_fails_closed(
    size: int | None, standalone: bool, suffix: str, closed: bool
) -> None:
    with pytest.raises(LiveParserError):
        _run(_block(_BASH, suffix, closed=closed), size, standalone, repair=False)


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize(
    "suffix", [",,", "//", ',""', ',,"', ";;", '";', ';"', '""', "};"]
)
def test_repeated_and_mixed_artifacts_fail_closed(
    size: int | None, standalone: bool, closed: bool, suffix: str
) -> None:
    with pytest.raises(LiveParserError):
        _run(_block(_BASH, suffix, closed=closed), size, standalone)


_BAD_BODIES = [
    '{"name":"write_file","arguments":{"path":"x"}',
    _inner(_BASH) + " trailing prose",
    _inner(_BASH) + _OPEN + _inner(_READ),
    '{"name":"bash"}',
    '{"name":"bash","arguments":null}',
    '{"name":"bash","arguments":"{}"}',
    "[1,2]",
]
_STRICT_BAD_BODIES = [
    '{"name":"bash","name":"read","arguments":{}}',
    '{"name":"bash","arguments":{"x":1,"x":2}}',
    '{"name":"bash","arguments":{"x":NaN}}',
    '{"name":"bash","arguments":{"x":Infinity}}',
    '{"name":"bash","arguments":{"x":-Infinity}}',
    '{"name":"bash","arguments":{"x":"line\nbreak"}}',
    r'{"name":"bash","arguments":{"x":"bad\q"}}',
    '{"name":"bash","arguments":{"x":"bad "quote""}}',
    "[1,2]",
]


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("body", _BAD_BODIES + _STRICT_BAD_BODIES)
def test_invalid_eof_remains_unclosed(
    size: int | None, standalone: bool, body: str
) -> None:
    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        _run(_OPEN + body, size, standalone)


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("body", _STRICT_BAD_BODIES)
@pytest.mark.parametrize("suffix", [",", "/", ',"'])
def test_multicorruption_is_not_repaired(
    size: int | None, standalone: bool, body: str, suffix: str
) -> None:
    with pytest.raises(LiveParserError):
        _run(_OPEN + body + suffix + _CLOSE, size, standalone)


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
def test_unknown_tool_eof_fails_closed(size: int | None, standalone: bool) -> None:
    with pytest.raises(LiveParserError, match="unclosed tool_call block"):
        _run(
            _block(_BASH, closed=False),
            size,
            standalone,
            schemas={"read": {"type": "object"}},
        )


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("size", _SIZES)
def test_known_tool_eof_recovers(size: int | None, standalone: bool) -> None:
    assert _run(
        _block(_BASH, closed=False),
        size,
        standalone,
        schemas={"bash": {"type": "object"}},
    ) == [_BASH]
