# pyright: strict
import json
from collections.abc import Callable, Mapping

import pytest

from core.tool_brace_boundary_repair import (
    repair_arguments_boundary,
    repair_early_arguments_close,
    repair_missing_arguments_close,
    repair_missing_comma_before_meta,
)
from typing import Any, cast

from core.tool_emulation import LiveParserError, StreamNormalizer, build_tool_schemas
from core.tool_envelope_reconstruct import reconstruct_tool_call
from core.tool_post_call_policy import PostCallPolicy

_MISSING = '{"arguments":{"command":"echo hi","id":"call-1","name":"shell"}'
_MISSING_READ = '{"arguments":{"path":"a.py","name":"read"}'
_EARLY = (
    '{"arguments":{"path":"a.py"},"old":"x","new":"y"},'
    '"id":"call-1","name":"edit"}'
)
_COMMA = '{"arguments":{"path":"a.py"} "id":"call-1","name":"read"}'
_FRACTURED = '{"path":"/tmp/a"},"name":"read_demo"}'
_SHELL = {"name": "shell", "arguments": {"command": "echo hi"}}
_READ = {"name": "read", "arguments": {"path": "a.py"}}
_EDIT = {"name": "edit", "arguments": {"path": "a.py", "old": "x", "new": "y"}}


@pytest.mark.parametrize(
    ("repair", "raw", "expected"),
    [
        (repair_missing_arguments_close, _MISSING, _SHELL),
        (repair_missing_arguments_close, _MISSING_READ, _READ),
        (
            repair_missing_arguments_close,
            r'{"arguments":{"command":"echo \"{\"","name":"shell"}',
            {"name": "shell", "arguments": {"command": 'echo "{"'}},
        ),
        (repair_early_arguments_close, _EARLY, _EDIT),
        (
            repair_early_arguments_close,
            '{"arguments":{"command":"ls"},"timeout":15},"name":"terminal"}',
            {"name": "terminal", "arguments": {"command": "ls", "timeout": 15}},
        ),
        (repair_missing_comma_before_meta, _COMMA, _READ),
        (
            repair_missing_comma_before_meta,
            '{"arguments":{"path":"a.py"} "name":"read"}',
            _READ,
        ),
    ],
)
def test_repairs(
    repair: Callable[[str], str | None], raw: str, expected: Mapping[str, object]
) -> None:
    for candidate in (repair(raw), repair_arguments_boundary(raw)):
        assert candidate is not None
        parsed = cast("dict[str, object]", json.loads(candidate))
        assert {"name": parsed["name"], "arguments": parsed["arguments"]} == expected


def test_argument_key_constraints() -> None:
    fixed = repair_missing_arguments_close(
        _MISSING_READ, allowed_arg_keys=frozenset({"path"})
    )
    assert fixed is not None
    assert json.loads(fixed) == _READ
    assert repair_missing_arguments_close(
        _MISSING_READ, allowed_arg_keys=frozenset({"other"})
    ) is None
    assert repair_missing_arguments_close(
        _MISSING_READ, required_arg_keys=frozenset({"path", "line"})
    ) is None


def _schemas() -> list[dict[str, object]]:
    declarations = (
        ("shell", ("command",)),
        ("read", ("path",)),
        ("edit", ("path", "old", "new")),
    )
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "parameters": {
                    "type": "object",
                    "properties": {key: {"type": "string"} for key in keys},
                    "required": list(keys),
                    "additionalProperties": False,
                },
            },
        }
        for name, keys in declarations
    ]


def test_reconstruction_does_not_claim_early_close() -> None:
    result = reconstruct_tool_call(
        _EARLY, _schemas(), enabled=True, json_repair_enabled=True
    )
    assert result.outcome == "not_applicable"


def test_reconstruction_still_rejects_undeclared_fractured_call() -> None:
    result = reconstruct_tool_call(
        _FRACTURED, None, enabled=True, json_repair_enabled=True
    )
    assert result.outcome == "reject"
    assert result.reason == "undeclared_tool"


@pytest.mark.parametrize(
    "raw",
    [
        '{"arguments":{"path":"a","path":"b","name":"read"}',
        '{"arguments":{"path":NaN,"name":"read"}',
        '{"arguments":{"name":"other","path":"a"},"name":"read"}',
        '{"arguments":{"path":"a","id":"inner"} "id":"outer","name":"read"}',
        '{"arguments":{"path":"a","name":"/tmp/a"}',
        '{"arguments":{"path":"a"} "name":"read","extra":1}',
        '{"params":{"path":"a","name":"read"}',
    ],
    ids=["duplicate", "nan", "name", "id", "path_as_name", "extra", "prefix"],
)
def test_boundary_repair_fails_closed(raw: str) -> None:
    assert repair_arguments_boundary(raw) is None


def _normalize(
    raw: str, *, json_repair_enabled: bool, chunk_size: int | None = None
) -> tuple[object, ...]:
    normalizer = StreamNormalizer(strict_live=True, tool_schemas=build_tool_schemas(_schemas()))
    normalizer.configure_post_call_policy(
        PostCallPolicy(
            json_repair_enabled=json_repair_enabled,
            envelope_reconstruct_enabled=True,
        )
    )
    wire = f"<tool_call>{raw}</tool_call>"
    width = chunk_size if chunk_size is not None else len(wire)
    for start in range(0, len(wire), width):
        normalizer.feed(wire[start : start + width])
    normalizer.finish()
    return tuple(cast("list[dict[str, Any]]", normalizer.tool_calls))


@pytest.mark.parametrize("raw", [_MISSING, _EARLY, _COMMA], ids=["missing", "early", "comma"])
def test_json_repair_kill_switch(raw: str) -> None:
    with pytest.raises(LiveParserError):
        _normalize(raw, json_repair_enabled=False)


@pytest.mark.parametrize("tag", ["</tool>", "<tool_call>", "</tool_call>"])
def test_structural_tags_outside_strings_are_rejected(tag: str) -> None:
    raw = '{"arguments":{"path":"a.py",' + tag + '"name":"read"}'
    assert repair_arguments_boundary(raw) is None
    with pytest.raises(LiveParserError):
        _normalize(raw, json_repair_enabled=True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(_MISSING, _SHELL), (_EARLY, _EDIT), (_COMMA, _READ)],
    ids=["missing", "early", "comma"],
)
@pytest.mark.parametrize("chunk_size", [None, 1, 7], ids=["whole", "1B", "7B"])
def test_boundary_repair_is_chunk_invariant(
    raw: str, expected: Mapping[str, object], chunk_size: int | None
) -> None:
    canonical = _normalize(json.dumps(dict(expected)), json_repair_enabled=True)
    assert canonical
    assert _normalize(raw, json_repair_enabled=True, chunk_size=chunk_size) == canonical


def test_boundary_candidate_budget_prevents_repeated_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import tool_brace_boundary_repair as mod

    calls = 0

    def spy(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise AssertionError("parse_object_with_allowed_tail must not be called")

    monkeypatch.setattr(mod, "parse_object_with_allowed_tail", spy)
    extra = ',"id":"x"' * (mod.MAX_BOUNDARY_CANDIDATES + 2)
    raw = '{"arguments":{"a":"1"' + extra + ',"name":"read"}'
    assert repair_arguments_boundary(raw) is None
    assert calls == 0


def test_fractured_call_with_arguments_param_still_reconstructs() -> None:
    schemas = {
        "wrapper": {
            "type": "object",
            "properties": {
                "arguments": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                }
            },
            "required": ["arguments"],
            "additionalProperties": False,
        }
    }
    raw = '{"arguments":{"path":"a.py"}},"name":"wrapper"}'
    result = reconstruct_tool_call(raw, schemas, enabled=True, json_repair_enabled=True)
    assert result.outcome == "accept"
    assert result.call == {"name": "wrapper", "arguments": {"arguments": {"path": "a.py"}}}


def test_fractured_call_with_arguments_and_sibling_param_still_reconstructs() -> None:
    schemas = {
        "wrapper": {
            "type": "object",
            "properties": {
                "arguments": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
                "mode": {"type": "string"},
            },
            "required": ["arguments", "mode"],
            "additionalProperties": False,
        }
    }
    raw = '{"arguments":{"path":"a.py"},"mode":"check"},"name":"wrapper"}'
    result = reconstruct_tool_call(raw, schemas, enabled=True, json_repair_enabled=True)
    assert result.outcome == "accept"
    assert result.call == {
        "name": "wrapper",
        "arguments": {"arguments": {"path": "a.py"}, "mode": "check"},
    }


def test_missing_arguments_close_does_not_hoist_declared_id_param() -> None:
    raw = '{"arguments":{"path":"a.py","id":"record-7","name":"lookup"}'
    assert (
        repair_missing_arguments_close(
            raw,
            allowed_arg_keys=frozenset({"path", "id"}),
            required_arg_keys=frozenset({"path"}),
        )
        is None
    )
