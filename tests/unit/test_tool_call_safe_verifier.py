"""L1 unit tests for core.tool_call_safe_verifier (no I/O, no sleeps)."""

from __future__ import annotations

import json
import time

import pytest

import core.tool_call_safe_verifier as tcsv
from core.tool_call_safe_verifier import (
    StreamingToolCallVerifier,
    VerifyResult,
    verify_tool_call_payload,
)

OPEN_TAG = chr(60) + "tool_call>"
CLOSE_TAG = chr(60) + "/tool_call>"
CANARY = "sk-CANARY-SECRET-XYZ"
FAILURE_STATUSES = frozenset({"truncated", "ambiguous", "malformed", "oversize"})


def _wrap(body: str) -> str:
    return OPEN_TAG + body + CLOSE_TAG


def _call(name: str, arguments: object) -> str:
    body = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)
    return _wrap(body)


def _sized_payload(size: int) -> str:
    overhead = len(_call("write_file", {"content": ""}))
    payload = _call("write_file", {"content": "x" * (size - overhead)})
    assert len(payload) == size
    return payload


def _stream(payload: str, chunk_size: int = 64) -> VerifyResult:
    verifier = StreamingToolCallVerifier()
    for start in range(0, len(payload), chunk_size):
        verifier.feed(payload[start : start + chunk_size])
    return verifier.finalize()


def _best_stream_time(payload: str, rounds: int = 5) -> float:
    timings = []
    for _ in range(rounds):
        started = time.perf_counter()
        _stream(payload)
        timings.append(time.perf_counter() - started)
    return min(timings)


def _assert_success(result: VerifyResult, expected: list[tuple[str, dict]]) -> None:
    assert result.status not in FAILURE_STATUSES
    assert result.error_kind == ""
    assert [(call.name, call.arguments) for call in result.calls] == expected


def test_module_constants() -> None:
    assert tcsv.OPEN_TAG == OPEN_TAG
    assert tcsv.CLOSE_TAG == CLOSE_TAG
    assert tcsv.DEFAULT_MAX_CHARS == 262_144
    assert tcsv.DEFAULT_MAX_BYTES == 393_216


# --- valid payloads -------------------------------------------------------


def test_single_call_with_dict_arguments() -> None:
    arguments = {"path": "a.txt", "nested": {"n": [1, 2, 3]}, "flag": True}
    result = verify_tool_call_payload(_call("read_file", arguments))
    _assert_success(result, [("read_file", arguments)])
    assert result.calls[0].raw_len > 0
    assert result.calls[0].repaired is False


def test_single_call_with_json_string_arguments() -> None:
    arguments = {"path": "a.txt", "limit": 5}
    result = verify_tool_call_payload(_call("read_file", json.dumps(arguments)))
    _assert_success(result, [("read_file", arguments)])


def test_multiple_calls_preserve_order_and_mixed_argument_forms() -> None:
    first = {"path": "a.txt"}
    second = {"query": "needle"}
    payload = "\n".join(
        [_call("read_file", first), _call("search", json.dumps(second))]
    )
    result = verify_tool_call_payload(payload)
    _assert_success(result, [("read_file", first), ("search", second)])


# --- truncated / ambiguous ------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        '{"name": "read_file", "arguments": {"path": "a.t',
        '{"name": "read_file", "arguments": {"path": "a.txt"}}',
    ],
    ids=["cut-inside-string", "complete-json-no-close-tag"],
)
def test_unclosed_envelope_is_truncated(body: str) -> None:
    result = verify_tool_call_payload(OPEN_TAG + body)
    assert result.status == "truncated"
    assert result.outcome_kind == "truncated"
    assert result.error_kind == "unclosed_tool_call"
    assert not result.calls


def test_orphan_close_tag_is_ambiguous() -> None:
    result = verify_tool_call_payload("plain text " + CLOSE_TAG + " more text")
    assert result.status == "ambiguous"
    assert not result.calls


def test_close_tag_in_string_with_trailing_text_and_orphan_is_ambiguous() -> None:
    text = "before " + CLOSE_TAG + " after"
    payload = _call("echo", {"text": text}) + " trailing " + CLOSE_TAG
    result = verify_tool_call_payload(payload)
    assert result.status == "ambiguous"
    assert not result.calls


def test_close_tag_in_complete_string_never_yields_altered_call() -> None:
    arguments = {"text": "before " + CLOSE_TAG + " after"}
    result = verify_tool_call_payload(_call("echo", arguments))
    if result.calls:
        _assert_success(result, [("echo", arguments)])
    else:
        assert result.status == "ambiguous"


def test_close_tag_in_unfinished_string_never_yields_call() -> None:
    body = '{"name": "echo", "arguments": {"text": "before '
    payload = OPEN_TAG + body + CLOSE_TAG + " trailing text"
    result = verify_tool_call_payload(payload)
    assert result.status in FAILURE_STATUSES
    assert not result.calls


# --- malformed / oversize -------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "{not json}",
        '{"name": "x", "arguments": {"v": NaN}}',
        '{"name": "x", "arguments": {"v": Infinity}}',
        '{"name": "x", "arguments": {"v": -Infinity}}',
        '{"arguments": {"v": 1}}',
        '{"name": "x", "arguments": [1, 2]}',
        '{"name": "x", "arguments": 7}',
        '{"name": "x", "arguments": "[1, 2]"}',
    ],
    ids=[
        "invalid-json",
        "nan",
        "infinity",
        "negative-infinity",
        "missing-name",
        "list-arguments",
        "int-arguments",
        "json-string-list-arguments",
    ],
)
def test_malformed_payloads(body: str) -> None:
    result = verify_tool_call_payload(_wrap(body))
    assert result.status == "malformed"
    assert not result.calls


def test_oversize_by_chars() -> None:
    payload = _call("echo", {"text": "x" * 200})
    result = verify_tool_call_payload(payload, max_chars=len(payload) - 1)
    assert result.status == "oversize"
    assert not result.calls


def test_oversize_by_bytes_only() -> None:
    payload = _call("echo", {"text": chr(0x20AC) * 200})
    byte_len = len(payload.encode("utf-8"))
    assert byte_len - 1 > len(payload)
    result = verify_tool_call_payload(
        payload, max_chars=len(payload) + 1, max_bytes=byte_len - 1
    )
    assert result.status == "oversize"
    assert not result.calls


def test_oversize_with_default_limits() -> None:
    result = verify_tool_call_payload(_sized_payload(tcsv.DEFAULT_MAX_CHARS + 1))
    assert result.status == "oversize"
    assert not result.calls


# --- redaction ------------------------------------------------------------


@pytest.mark.parametrize("filler", ["", "z " * 600], ids=["short", "long"])
def test_tail_capture_redacts_canary(filler: str) -> None:
    head = '{"name": "login", "arguments": {"note": "' + filler
    payload = OPEN_TAG + head + '", "api_key": "' + CANARY + '"'
    result = verify_tool_call_payload(payload, allow_tail_capture=True)
    assert result.status == "truncated"
    assert CANARY not in result.redacted_tail
    assert len(result.redacted_tail) <= 512


def test_tail_is_not_captured_by_default() -> None:
    payload = OPEN_TAG + '{"name": "login", "arguments": {"api_key": "' + CANARY
    result = verify_tool_call_payload(payload)
    assert result.status == "truncated"
    assert result.redacted_tail == ""


# --- streaming ------------------------------------------------------------


def test_emit_verified_marks_ledger_before_callback() -> None:
    verifier = StreamingToolCallVerifier()
    verifier.feed(_call("echo", {"text": "hi"}))
    result = verifier.finalize()
    assert verifier.ledger.possibly_emitted is False
    seen: list[tuple[bool, bool]] = []

    def emit(*_args: object) -> None:
        ledger = verifier.ledger
        seen.append((ledger.possibly_emitted, ledger.can_blind_retry()))

    verifier.emit_verified(result.calls[0], emit)
    assert seen == [(True, False)]
    assert verifier.ledger.can_blind_retry() is False


def test_emit_verified_keeps_mark_when_callback_raises() -> None:
    verifier = StreamingToolCallVerifier()
    verifier.feed(_call("echo", {"text": "hi"}))
    result = verifier.finalize()

    def emit(*_args: object) -> None:
        raise RuntimeError("client went away")

    with pytest.raises(RuntimeError, match="client went away"):
        verifier.emit_verified(result.calls[0], emit)
    assert verifier.ledger.possibly_emitted is True
    assert verifier.ledger.can_blind_retry() is False


@pytest.mark.parametrize("chunk_size", [1, 7, 64])
def test_streaming_matches_single_shot_for_split_tags(chunk_size: int) -> None:
    payload = _call("a", {"x": 1}) + "\n" + _call("b", {"y": "two"})
    assert _stream(payload, chunk_size) == verify_tool_call_payload(payload)


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (OPEN_TAG + '{"name": "x"', "truncated"),
        (_wrap("{not json}"), "malformed"),
        ("text " + CLOSE_TAG, "ambiguous"),
    ],
    ids=["truncated", "malformed", "ambiguous"],
)
def test_streaming_reports_failure_status(payload: str, status: str) -> None:
    result = _stream(payload, 3)
    assert result.status == status
    assert not result.calls


def test_streaming_64_byte_chunks_scale_linearly() -> None:
    payload_16k = _sized_payload(16 * 1024)
    payload_64k = _sized_payload(64 * 1024)
    for payload in (payload_16k, payload_64k):
        streamed = _stream(payload)
        assert len(streamed.calls) == 1
        assert streamed == verify_tool_call_payload(payload)

    t_16k = _best_stream_time(payload_16k)
    t_64k = _best_stream_time(payload_64k)
    assert t_64k / max(t_16k, 1e-6) <= 10.0
