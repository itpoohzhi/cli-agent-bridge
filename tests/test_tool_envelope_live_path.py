"""W8 E2E/L1: живой StreamNormalizer с tail scanner, envelope guard и CLM-10 редактированием."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from core.tool_emulation import (
    LiveParserError,
    StreamNormalizer,
    _parse_tool_call_block,
    build_tool_schemas,
    finalize_turn,
)
from core.tool_post_call_policy import PostCallPolicy

_CORPUS_PATH = Path(__file__).with_name("fixtures") / "tool_block_corpus.json"
_SCHEMAS = cast("dict[str, dict[str, Any]]", json.loads(_CORPUS_PATH.read_text(encoding="utf-8"))["schemas"])

_C1 = '<tool_call>{"name":"read_file","arguments":{"path":"src/a.py"}}</tool_call>'
_C2 = '<tool_call>{"name":"write_file","arguments":{"path":"b.py"}}</tool_call>'
_ORPHAN = "ok </tool_call> tail "
_TWO_CALL_PAYLOAD = _C1 + _ORPHAN + _C2
_SECRET_BEARER = "curl -H 'Authorization: Bearer SECRET_CANARY_123'"
_SECRET_ARG = "RAW_ARG_CANARY_456"
_CANARIES = ("SECRET_CANARY_123", _SECRET_ARG)


def _openai_schemas(names: tuple[str, ...]) -> dict[str, Any]:
    tools = [
        {"type": "function", "function": {"name": name, "parameters": _SCHEMAS[name]}}
        for name in names
    ]
    return build_tool_schemas(tools)


def _raw_schemas(names: tuple[str, ...]) -> dict[str, Any]:
    return {name: _SCHEMAS[name] for name in names}


def _run_chunks(
    chunks: list[str],
    *,
    policy: PostCallPolicy | None = None,
    tool_schemas: dict[str, Any] | None = None,
    strict_live: bool = True,
) -> tuple[StreamNormalizer, LiveParserError | None]:
    norm = StreamNormalizer(strict_live=strict_live, tool_schemas=tool_schemas)
    if policy is not None:
        norm.configure_post_call_policy(policy)
    try:
        for chunk in chunks:
            norm.feed_text(chunk)
        norm.finish()
    except LiveParserError as exc:
        return norm, exc
    return norm, None


@pytest.mark.parametrize("cutoff", [False, True])
@pytest.mark.parametrize("tail_scan", [False, True])
def test_all_167_two_chunk_splits_have_zero_silent_loss(cutoff: bool, tail_scan: bool) -> None:
    splits = range(1, len(_TWO_CALL_PAYLOAD))
    assert len(splits) == 167
    policy = PostCallPolicy(cutoff_enabled=cutoff, tail_scan_enabled=tail_scan)
    both = 0
    errors = 0
    for idx in splits:
        norm, exc = _run_chunks([_TWO_CALL_PAYLOAD[:idx], _TWO_CALL_PAYLOAD[idx:]], policy=policy)
        if cutoff and tail_scan:
            assert exc is None, f"split={idx}: {exc}"
            assert [c["name"] for c in norm.tool_calls] == ["read_file", "write_file"]
            both += 1
        else:
            assert exc is not None, f"split={idx} silently dropped call"
            errors += 1
    if cutoff and tail_scan:
        assert both == 167 and errors == 0
    else:
        assert errors == 167 and both == 0


@pytest.mark.parametrize("tail", ["<tool_", "<t", "<i", "<tool_call", "<invoke"])
def test_eof_partial_marker_fails_closed(tail: str) -> None:
    policy = PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=True)
    payload = _C1 + _ORPHAN + tail
    norm, exc = _run_chunks([payload], policy=policy)
    assert exc is not None
    assert "incomplete post-call marker" in str(exc)
    assert [c["name"] for c in norm.tool_calls] == ["read_file"]


@pytest.mark.parametrize("tail", ["a <", "<", "", "done", "<t> ok"])
def test_eof_lone_lt_or_plain_tail_completes_cleanly(tail: str) -> None:
    policy = PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=True)
    norm, exc = _run_chunks([_C1 + _ORPHAN + tail], policy=policy)
    assert exc is None
    assert [c["name"] for c in norm.tool_calls] == ["read_file"]


def test_quoted_call_in_prose_never_silently_dropped() -> None:
    prose = "Формат такой: `<tool_call>` и JSON внутри."
    # После orphan </tool_call> оба режима tail_scan не теряют маркер молча (fail-closed 502).
    for tail_scan in (False, True):
        policy = PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=tail_scan)
        norm, exc = _run_chunks([_C1 + _ORPHAN + prose], policy=policy)
        assert exc is not None
        assert [c["name"] for c in norm.tool_calls] == ["read_file"]
    # Без отсечения inline-код в прозе остаётся текстом, а оба вызова доставляются.
    norm_active, exc_active = _run_chunks([prose + _C1 + _C2])
    assert exc_active is None
    assert [c["name"] for c in norm_active.tool_calls] == ["read_file", "write_file"]


@pytest.mark.parametrize("tail_scan", [False, True])
def test_invoke_after_orphan_close_reopens_or_fails_closed(tail_scan: bool) -> None:
    invoke = '<invoke name="write_file"><parameter name="path">b.py</parameter></invoke>'
    policy = PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=tail_scan)
    norm, exc = _run_chunks([_C1 + _ORPHAN + invoke], policy=policy)
    if tail_scan:
        assert exc is None
        assert [c["name"] for c in norm.tool_calls] == ["read_file", "write_file"]
    else:
        assert exc is not None
        assert [c["name"] for c in norm.tool_calls] == ["read_file"]


@pytest.mark.parametrize("schemas_fn", [_raw_schemas, _openai_schemas], ids=["raw", "openai"])
def test_terminal_hoist_envelope_respects_flag(schemas_fn: Any) -> None:
    block = '<tool_call>{"arguments":{"name":"terminal","command":"echo 1"}}</tool_call>'
    schemas = schemas_fn(("terminal",))
    _, exc_off = _run_chunks(
        [block],
        tool_schemas=schemas,
        policy=PostCallPolicy(json_repair_enabled=True, envelope_normalization_enabled=False),
    )
    assert exc_off is not None
    norm_on, exc_on = _run_chunks(
        [block],
        tool_schemas=schemas,
        policy=PostCallPolicy(envelope_normalization_enabled=True),
    )
    assert exc_on is None
    assert norm_on.tool_calls == [{"name": "terminal", "arguments": {"command": "echo 1"}}]


@pytest.mark.parametrize("schemas_fn", [_raw_schemas, _openai_schemas], ids=["raw", "openai"])
def test_skill_view_keeps_name_argument(schemas_fn: Any) -> None:
    block = '<tool_call>{"name":"skill_view","arguments":{"name":"review"}}</tool_call>'
    norm, exc = _run_chunks(
        [block],
        tool_schemas=schemas_fn(("terminal", "skill_view")),
        policy=PostCallPolicy(envelope_normalization_enabled=True),
    )
    assert exc is None
    assert norm.tool_calls == [{"name": "skill_view", "arguments": {"name": "review"}}]


@pytest.mark.parametrize("schemas_fn", [_raw_schemas, _openai_schemas], ids=["raw", "openai"])
def test_cron_add_rival_blocks_hoist_fail_closed(schemas_fn: Any) -> None:
    block = '<tool_call>{"arguments":{"name":"terminal","command":"echo 1"}}</tool_call>'
    norm, exc = _run_chunks(
        [block],
        tool_schemas=schemas_fn(("terminal", "cron_add")),
        policy=PostCallPolicy(envelope_normalization_enabled=True, json_repair_enabled=True),
    )
    assert exc is not None
    assert norm.tool_calls == []


@pytest.mark.parametrize("schemas", [None, _raw_schemas(("terminal", "skill_view")), _openai_schemas(("terminal", "skill_view"))])
def test_name_conflict_fails_closed_even_with_json_repair(schemas: dict[str, Any] | None) -> None:
    block = '<tool_call>{"name":"skill_view","arguments":{"name":"terminal"}}</tool_call>'
    norm, exc = _run_chunks(
        [block],
        tool_schemas=schemas,
        policy=PostCallPolicy(json_repair_enabled=True, envelope_normalization_enabled=True),
    )
    assert exc is not None
    assert norm.tool_calls == []


def test_parse_block_defaults_preserve_tolerant_syntax_repair() -> None:
    assert _parse_tool_call_block('{"name":"a","arguments":{"x":1}}}') == {"name": "a", "arguments": {"x": 1}}
    assert _parse_tool_call_block('{"name":"skill_view","arguments":{"name":"terminal"}}') is None
    assert _parse_tool_call_block('{"arguments":{"name":"terminal","command":"echo 1"}}') is None


def test_secret_canary_redacted_on_all_live_parser_errors(caplog: pytest.LogCaptureFixture) -> None:
    secret_call = (
        '<tool_call>{"name":"bash","arguments":{"command":"'
        f'{_SECRET_BEARER} --data {_SECRET_ARG}'
        '"}}</tool_call>'
    )
    cases = [
        (_C1 + _ORPHAN + secret_call, PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=False)),
        (secret_call[:-12], PostCallPolicy()),
        (_C1 + "</tool_call> " + _SECRET_BEARER + " " + _SECRET_ARG, PostCallPolicy(cutoff_enabled=False)),
        (
            '<tool_call>{"name":"skill_view","arguments":{"name":"terminal","command":"'
            f'{_SECRET_BEARER} {_SECRET_ARG}'
            '"}}</tool_call>',
            PostCallPolicy(json_repair_enabled=True),
        ),
    ]
    with caplog.at_level(logging.WARNING):
        for payload, policy in cases:
            caplog.clear()
            _, exc = _run_chunks([payload], policy=policy)
            assert exc is not None
            combined = str(exc) + "\n" + caplog.text
            for canary in _CANARIES:
                assert canary not in combined


def test_finalize_turn_docstring_is_vendor_neutral() -> None:
    doc = inspect.getdoc(finalize_turn) or ""
    assert "droid" not in doc.lower()
