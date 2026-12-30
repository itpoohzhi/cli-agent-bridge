"""L1/F-FSM-I2 security regression tests for EOF multi-tool recovery (PV-01)."""

from __future__ import annotations

import random
from typing import Any

import pytest

from core.tool_emulation import LiveParserError, StreamNormalizer, build_tool_schemas
from core.tool_eof_multi_recovery import (
    FLAG_KEY,
    is_eof_multi_recovery_enabled,
    recover_eof_multi_tool_blocks,
)
from core.tool_post_call_policy import PostCallPolicy

_OPEN = "<tool_call>"
_CLOSE = "</tool_call>"
_TOOLS = frozenset({"bash"})
_VALID_LS = '{"name":"bash","arguments":{"command":"ls"}}'
_VALID_PWD_WITH_ID = '{"name":"bash","id":"c2","arguments":{"command":"pwd"}}'
_TWO_BLOCK_EOF = f"{_OPEN}{_VALID_LS} {_OPEN}{_VALID_PWD_WITH_ID}"

_BASH_SCHEMAS: dict[str, Any] = build_tool_schemas(
    [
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
        }
    ]
)


def _chunk_payload(payload: str, mode: str) -> list[str]:
    if mode == "1-chunk":
        return [payload]
    if mode == "1-byte":
        return [payload[i : i + 1] for i in range(len(payload))]
    if mode == "7-byte":
        return [payload[i : i + 7] for i in range(0, len(payload), 7)]
    if mode == "random-seed-42":
        rng = random.Random(42)
        chunks: list[str] = []
        pos = 0
        while pos < len(payload):
            step = rng.randint(1, 11)
            chunks.append(payload[pos : pos + step])
            pos += step
        return chunks
    raise ValueError(f"unsupported chunk mode: {mode}")


def _build_normalizer() -> StreamNormalizer:
    normalizer = StreamNormalizer(tool_schemas=_BASH_SCHEMAS, strict_live=True)
    normalizer.configure_post_call_policy(PostCallPolicy(json_repair_enabled=True))
    return normalizer


@pytest.mark.parametrize(
    ("case_id", "body"),
    [
        ("tool_conflict", '{"name":"bash","tool":"other","arguments":{"command":"ls"}}'),
        ("tool_name_conflict", '{"name":"bash","tool_name":"other","arguments":{"command":"ls"}}'),
        (
            "function_alias_with_name",
            '{"name":"bash","function":{"name":"other","arguments":{}},"arguments":{"command":"ls"}}',
        ),
        (
            "function_alias_only",
            '{"function":{"name":"bash","arguments":{"command":"ls"}}}',
        ),
        ("unknown_extra_key", '{"name":"bash","arguments":{"command":"ls"},"extra":1}'),
        ("type_key", '{"name":"bash","type":"function","arguments":{"command":"ls"}}'),
        ("id_bool", '{"name":"bash","id":true,"arguments":{"command":"ls"}}'),
        ("id_int", '{"name":"bash","id":123,"arguments":{"command":"ls"}}'),
        ("id_dict", '{"name":"bash","id":{"k":"v"},"arguments":{"command":"ls"}}'),
        ("id_null", '{"name":"bash","id":null,"arguments":{"command":"ls"}}'),
        ("id_empty", '{"name":"bash","id":"","arguments":{"command":"ls"}}'),
        ("id_whitespace", '{"name":"bash","id":"   ","arguments":{"command":"ls"}}'),
        ("id_path_traversal", '{"name":"bash","id":"../call_1","arguments":{"command":"ls"}}'),
        ("id_slash", '{"name":"bash","id":"a/b","arguments":{"command":"ls"}}'),
    ],
)
def test_pv01_rejects_conflicting_aliases_extra_keys_and_bad_id(
    case_id: str, body: str
) -> None:
    raw = f"{_OPEN}{body}"
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=_TOOLS) is None, case_id
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=None) is None, case_id


def test_pv01_accepts_valid_id() -> None:
    body = '{"name":"bash","id":"call_123","arguments":{"command":"ls"}}'
    result = recover_eof_multi_tool_blocks(f"{_OPEN}{body}", enabled=True, tool_names=_TOOLS)
    assert result == (body,)


@pytest.mark.parametrize(
    ("case_id", "body"),
    [
        ("dup_top_key", '{"name":"bash","name":"bash","arguments":{"command":"ls"}}'),
        ("dup_nested_key", '{"name":"bash","arguments":{"command":"ls","command":"pwd"}}'),
        ("path_unix", '{"name":"/bin/bash","arguments":{"command":"ls"}}'),
        ("path_backslash", '{"name":"bin\\\\bash","arguments":{"command":"ls"}}'),
        ("path_dotdot", '{"name":"..bash","arguments":{"command":"ls"}}'),
        ("invalid_json", '{"name":"bash","arguments":{"command":broken}}'),
        ("nan_const", '{"name":"bash","arguments":{"n":NaN}}'),
        ("pos_inf_const", '{"name":"bash","arguments":{"n":Infinity}}'),
        ("neg_inf_const", '{"name":"bash","arguments":{"n":-Infinity}}'),
        ("overflow_float_1e400", '{"name":"bash","arguments":{"n":1e400}}'),
        ("overflow_float_neg_1e400", '{"name":"bash","arguments":{"n":-1e400}}'),
        ("trunc_json", '{"name":"bash","arguments":{"command":"ls"'),
        (
            "close_tag_inside_string",
            f'{{"name":"bash","arguments":{{"command":"echo {_CLOSE}"}}}}',
        ),
    ],
)
def test_security_negatives_and_non_finite_floats_fail_closed(
    case_id: str, body: str
) -> None:
    raw = f"{_OPEN}{body}"
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=None) is None, case_id
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=_TOOLS) is None, case_id


def test_b721_args_only_without_top_level_name_fails_closed() -> None:
    raw = f'{_OPEN}{{"arguments":{{"name":"bash","command":"ls"}}}}'
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=None) is None
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names=_TOOLS) is None


@pytest.mark.parametrize(
    ("case_id", "bad_block"),
    [
        ("conflict_tool", '{"name":"bash","tool":"other","arguments":{"command":"pwd"}}'),
        ("extra_key", '{"name":"bash","extra":1,"arguments":{"command":"pwd"}}'),
        ("nan_value", '{"name":"bash","arguments":{"n":NaN}}'),
        ("dup_key", '{"name":"bash","name":"bash","arguments":{"command":"pwd"}}'),
    ],
)
def test_mixed_batches_are_strictly_all_or_nothing(case_id: str, bad_block: str) -> None:
    raw_valid_first = f"{_OPEN}{_VALID_LS} {_OPEN}{bad_block}"
    raw_bad_first = f"{_OPEN}{bad_block} {_OPEN}{_VALID_LS}"
    assert (
        recover_eof_multi_tool_blocks(raw_valid_first, enabled=True, tool_names=_TOOLS) is None
    ), case_id
    assert (
        recover_eof_multi_tool_blocks(raw_bad_first, enabled=True, tool_names=_TOOLS) is None
    ), case_id


def test_positive_two_block_eof_recovery() -> None:
    result = recover_eof_multi_tool_blocks(_TWO_BLOCK_EOF, enabled=True, tool_names=_TOOLS)
    assert result is not None
    assert len(result) == 2
    assert result == (_VALID_LS, _VALID_PWD_WITH_ID)


def test_flag_and_max_blocks_guards() -> None:
    assert is_eof_multi_recovery_enabled({}) is False
    assert is_eof_multi_recovery_enabled({FLAG_KEY: "true"}) is True
    assert recover_eof_multi_tool_blocks(_TWO_BLOCK_EOF, enabled=False, tool_names=_TOOLS) is None
    assert (
        recover_eof_multi_tool_blocks(
            _TWO_BLOCK_EOF, enabled=True, tool_names=_TOOLS, max_blocks=1
        )
        is None
    )


@pytest.mark.parametrize("chunk_mode", ["1-chunk", "1-byte", "7-byte", "random-seed-42"])
def test_stream_normalizer_chunk_boundary_invariance_positive(
    monkeypatch: pytest.MonkeyPatch, chunk_mode: str
) -> None:
    monkeypatch.setenv(FLAG_KEY, "true")
    normalizer = _build_normalizer()
    for chunk in _chunk_payload(_TWO_BLOCK_EOF, chunk_mode):
        normalizer.feed_text(chunk)
    normalizer.finish()

    assert normalizer.tool_calls == [
        {"name": "bash", "arguments": {"command": "ls"}},
        {"name": "bash", "arguments": {"command": "pwd"}},
    ]


@pytest.mark.parametrize("chunk_mode", ["1-chunk", "1-byte", "7-byte", "random-seed-42"])
@pytest.mark.parametrize(
    "bad_second",
    [
        '{"name":"bash","tool":"other","arguments":{"command":"pwd"}}',
        '{"name":"bash","extra":1,"arguments":{"command":"pwd"}}',
    ],
)
def test_stream_normalizer_chunk_boundary_invariance_rejects_pv01(
    monkeypatch: pytest.MonkeyPatch, chunk_mode: str, bad_second: str
) -> None:
    monkeypatch.setenv(FLAG_KEY, "true")
    payload = f"{_OPEN}{_VALID_LS} {_OPEN}{bad_second}"
    normalizer = _build_normalizer()
    for chunk in _chunk_payload(payload, chunk_mode):
        normalizer.feed_text(chunk)
    with pytest.raises(LiveParserError):
        normalizer.finish()
    assert normalizer.tool_calls == []


def test_max_blocks_overflow_rejects_trailing() -> None:
    raw = (
        '<tool_call>{"name":"bash","arguments":{"command":"ls"}}'
        ' <tool_call>{"name":"bash","arguments":{"command":"pwd"}}'
    )
    assert recover_eof_multi_tool_blocks(raw, enabled=True, tool_names={"bash"}, max_blocks=1) is None


def test_padded_name_and_id_rejected() -> None:
    padded_name = '<tool_call>{"name":" bash ","arguments":{"command":"ls"}}'
    padded_id = '<tool_call>{"name":"bash","id":" c1 ","arguments":{"command":"ls"}}'
    assert recover_eof_multi_tool_blocks(padded_name, enabled=True, tool_names={"bash"}) is None
    assert recover_eof_multi_tool_blocks(padded_id, enabled=True, tool_names={"bash"}) is None
