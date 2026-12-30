"""Regression tests for the resident empty-result diagnostic and its kill switch."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import fields, replace
from typing import cast

import pytest

from core import request_retry_resident as retry
from core.stdio_resident.codex_commentary_policy import COMMENTARY_POLICY_ENV
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from core.stdio_resident.protocol_driver import DecodedChunk

_FLAG = "BRIDGE_EMPTY_RESULT_DIAG_V2"
_SHA_ENV = "BRIDGE_GIT_HEAD_SHA"
_THREAD, _TURN = "thread-1", "turn-1"
_V2_SUFFIX = (
    " req_id=%s release=%s text_len=%d content_parts=%d delta_seen=%d delta_dropped=%d"
    " item_text_dropped=%d nonstring_text=%d item_no_turn=%d item_types=%s out_tok=%d"
    " turn_status=%s saw_nonempty_delta=%s"
)
_FrameBase = tuple[DecodedChunk, str]


def _decode(driver: CodexAppServerV2Driver, method: str, **params: object) -> DecodedChunk | None:
    frame = {"jsonrpc": "2.0", "method": method, "params": {"threadId": _THREAD, **params}}
    return driver.decode_line(json.dumps(frame) + "\n")


def _driver() -> CodexAppServerV2Driver:
    driver = CodexAppServerV2Driver()
    driver._state = ProtocolState(  # pyright: ignore[reportPrivateUsage]
        phase=ProtocolPhase.THREAD_READY, thread_id=_THREAD, suppress_tools=True,
    )
    driver.encode_turn("Diagnostic fixture prompt.")
    return driver


@pytest.fixture
def diag(monkeypatch: pytest.MonkeyPatch) -> retry.EmptyResultDiagAccumulator:
    monkeypatch.setenv(_FLAG, "on")
    monkeypatch.delenv(_SHA_ENV, raising=False)
    return retry.EmptyResultDiagAccumulator(model="gpt-6.1-sol")


@pytest.fixture
def frame_base(monkeypatch: pytest.MonkeyPatch) -> _FrameBase:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver()
    _decode(driver, "turn/started", turn={"id": _TURN})
    chunk = _decode(
        driver, "item/completed", turnId=_TURN,
        item={"id": "seed", "type": "agentMessage", "phase": "final_answer", "text": "seed"},
    )
    assert chunk is not None
    # Keep the driver's real chunk shape when injecting frames the decoder may discard.
    for field in fields(chunk):
        value: object = getattr(chunk, field.name)
        if isinstance(value, Mapping):
            if cast(Mapping[str, object], value).get("method") == "item/completed":
                return chunk, field.name
    pytest.fail("The decoded completion did not retain its diagnostic frame")


def _frame(
    base: _FrameBase, method: str | None, params: dict[str, object] | None, *, text: str = "",
) -> DecodedChunk:
    chunk, raw_field = base
    raw: dict[str, object] = {"params": params}
    if method is None:
        raw["_bridge_provenance"] = {"item_completed": True}
    else:
        raw["method"] = method
    return replace(chunk, text=text, **{raw_field: raw})


def _warning(
    caplog: pytest.LogCaptureFixture, diag: retry.EmptyResultDiagAccumulator, *,
    req_id: str | None = None, prompt: str = "", has_semantics: bool = False,
) -> logging.LogRecord:
    request = {
        "_retry_empty_result_detection_enabled": True,
        "request_id": req_id, "_request_id": req_id, "req_id": req_id, "prompt": prompt,
    }
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(retry.ResidentStreamError, match="empty_result"):
        retry.check_empty_terminal(request, has_semantics, diag=diag.snapshot())
    (record,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    return record


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("1", True), ("true", True), ("on", True), ("yes", True),
     ("0", False), ("false", False), ("off", False), ("", False)],
)
def test_diag_v2_flag(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool) -> None:
    if value is None:
        monkeypatch.delenv(_FLAG, raising=False)
    else:
        monkeypatch.setenv(_FLAG, value)
    assert retry.diag_v2_enabled() is expected


@pytest.mark.parametrize("value", [None, "off"])
def test_disabled_keeps_exact_legacy_format_and_skips_v2_counts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    frame_base: _FrameBase, value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv(_FLAG, raising=False)
    else:
        monkeypatch.setenv(_FLAG, value)
    diag = retry.EmptyResultDiagAccumulator(model="gpt-6.1-sol")
    diag.observe(_frame(frame_base, "item/completed", {
        "item": {"type": "agentMessage", "text": "lost", "content": [{"text": 1}]},
    }))
    diag.observe(_frame(frame_base, "item/agentMessage/delta", {"delta": "lost"}))
    terminal = _frame(frame_base, "turn/completed", {"turn": {"status": "completed"}}, text="decoded")
    diag.observe(replace(terminal, usage={"output_tokens": 9}))
    assert (diag.text_len, diag.content_parts, diag.delta_seen, diag.delta_dropped) == (0, 0, 0, 0)
    assert (diag.item_text_dropped, diag.nonstring_text, diag.item_no_turn, diag.out_tok) == (0, 0, 0, -1)
    assert not diag.item_types and not diag.saw_nonempty_delta and diag.turn_status == "none"
    record = _warning(caplog, diag)
    legacy_format = retry._LEGACY_DIAG_FORMAT  # pyright: ignore[reportPrivateUsage]
    assert record.msg == legacy_format
    assert record.getMessage() == legacy_format % record.args
    assert " req_id=" not in record.getMessage()


@pytest.mark.parametrize(
    ("delta", "text", "seen", "dropped", "nonstring"),
    [("", "", False, 0, 0), (None, "", False, 0, 0), ("answer", "", True, 1, 0),
     (" ", "", True, 1, 0), ({"text": "x"}, "", False, 1, 1),
     ("answer", "answer", True, 0, 0), ({"text": "x"}, "x", False, 0, 1)],
)
def test_delta_counters(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase,
    delta: object, text: str, seen: bool, dropped: int, nonstring: int,
) -> None:
    diag.observe(_frame(frame_base, "item/agentMessage/delta", {"delta": delta}, text=text))
    assert diag.delta_seen == 1
    assert diag.saw_nonempty_delta is seen
    assert (diag.delta_dropped, diag.nonstring_text, diag.text_len) == (dropped, nonstring, len(text))


@pytest.mark.parametrize(
    ("item", "text", "parts", "dropped", "nonstring"),
    [
        ({"text": "answer"}, "", 0, 1, 0),
        ({"text": "answer"}, "answer", 0, 0, 0),
        ({"content": [{"type": "text", "text": ""}]}, "", 1, 0, 0),
        ({"content": [None, {"text": "answer"}]}, "", 2, 1, 0),
        ({"text": {"a": 1}}, "", 0, 0, 1),
        ({"content": "oops"}, "", 0, 0, 1),
        ({"text": 1, "content": "oops"}, "", 0, 0, 2),
        ({"text": 1, "content": [{"text": 2}, {"text": False}]}, "", 2, 0, 1),
        ({"phase": "commentary", "text": "thinking"}, "", 0, 0, 0),
    ],
)
def test_completed_agent_message_counters(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase, item: dict[str, object],
    text: str, parts: int, dropped: int, nonstring: int,
) -> None:
    params = {"turnId": _TURN, "item": {"type": "agentMessage", **item}}
    diag.observe(_frame(frame_base, "item/completed", params, text=text))
    assert (diag.content_parts, diag.item_text_dropped, diag.nonstring_text) == (parts, dropped, nonstring)


def test_streamed_final_is_not_counted_as_a_dropped_item(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase,
) -> None:
    diag.observe(_frame(frame_base, "item/agentMessage/delta", {"delta": "answer"}, text="answer"))
    diag.observe(_frame(frame_base, "item/completed", {
        "turnId": _TURN, "item": {"type": "agentMessage", "phase": "final_answer", "text": "answer"},
    }))
    assert diag.saw_nonempty_delta and diag.item_text_dropped == 0


@pytest.mark.parametrize(
    ("method", "params", "count"),
    [(None, None, 0), ("item/started", {}, 0), ("item/completed", None, 1),
     ("item/completed", {}, 1), ("item/completed", {"turnId": None}, 1),
     ("item/completed", {"turnId": ""}, 1), ("item/completed", {"turnId": "  "}, 1),
     ("item/completed", {"turnId": 123}, 1), ("item/completed", {"turnId": _TURN}, 0)],
)
def test_missing_turn_counts_only_on_item_completed(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase,
    method: str | None, params: dict[str, object] | None, count: int,
) -> None:
    diag.observe(_frame(frame_base, method, params))
    assert diag.item_no_turn == count


@pytest.mark.parametrize(
    ("status", "expected"),
    [("completed", "completed"), ("canceled", "canceled"), ("cancelled", "cancelled"),
     ("inProgress", "inProgress"), ("completed\r\ninjected", "unknown")],
)
def test_only_completed_turns_with_status_update_turn_status(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase, status: str, expected: str,
) -> None:
    started = _frame(frame_base, "turn/started", {"turn": {"status": "inProgress"}})
    diag.observe(started)
    assert diag.turn_status == "none"
    diag.observe(_frame(frame_base, "turn/completed", {"turn": {"status": status}}))
    assert diag.turn_status == expected
    for params in (None, {}, {"turn": {}}, {"turn": {"status": None}}):
        diag.observe(_frame(frame_base, "turn/completed", params))
    diag.observe(started)
    assert diag.turn_status == expected


@pytest.mark.parametrize(
    ("item_type", "expected"),
    [(None, "-"), ("unrecognized\r\nsecret", "other"), ("userMessage", "userMessage"),
     ("plan", "plan"), ("contextCompaction", "contextCompaction"),
     ("enteredReviewMode", "enteredReviewMode"), ("exitedReviewMode", "exitedReviewMode")],
)
def test_logged_item_types(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase, caplog: pytest.LogCaptureFixture,
    item_type: str | None, expected: str,
) -> None:
    if item_type is not None:
        diag.observe(_frame(frame_base, "item/completed", {"turnId": _TURN, "item": {"type": item_type}}))
    assert f"item_types={expected}" in _warning(caplog, diag).getMessage().split()


@pytest.mark.parametrize(
    ("usage", "expected"),
    [(None, -1), ({}, -1), ({"output_tokens": 42}, 42), ({"completion_tokens": 17}, 17), ({"outputTokens": 9}, 9)],
)
def test_output_token_aliases(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase,
    usage: dict[str, int] | None, expected: int,
) -> None:
    diag.observe(replace(_frame(frame_base, "turn/completed", {"turn": {"status": "completed"}}), usage=usage))
    assert diag.out_tok == expected


@pytest.mark.parametrize(
    ("sha", "req_id", "release", "safe_id"),
    [(None, None, "-", "-"), ("ABCDEF0123" * 4, "req-42", "abcdef0123ab", "req-42"),
     ("AB" * 32, "x" * 64, "abababababab", "x" * 64),
     ("f" * 39, "x" * 65, "unknown", "x" * 64), ("z" * 40, "bad\r\nid", "unknown", "-")],
)
def test_release_and_request_id_hygiene(
    diag: retry.EmptyResultDiagAccumulator, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, sha: str | None, req_id: str | None, release: str, safe_id: str,
) -> None:
    if sha is not None:
        monkeypatch.setenv(_SHA_ENV, sha)
    message = _warning(caplog, diag, req_id=req_id).getMessage()
    assert f" req_id={safe_id} release={release} " in message
    assert "\r" not in message and "\n" not in message


def test_v2_format_and_emit_time_kill_switch(
    diag: retry.EmptyResultDiagAccumulator, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    v2 = _warning(caplog, diag)
    monkeypatch.setenv(_FLAG, "off")
    legacy = _warning(caplog, diag)
    assert legacy.msg == retry._LEGACY_DIAG_FORMAT  # pyright: ignore[reportPrivateUsage]
    assert v2.msg == legacy.msg + _V2_SUFFIX
    assert v2.getMessage().lower() == legacy.getMessage().lower() + (
        " req_id=- release=- text_len=0 content_parts=0 delta_seen=0 delta_dropped=0"
        " item_text_dropped=0 nonstring_text=0 item_no_turn=0 item_types=- out_tok=-1"
        " turn_status=none saw_nonempty_delta=false"
    )


def test_warning_never_logs_raw_payloads(
    diag: retry.EmptyResultDiagAccumulator, frame_base: _FrameBase,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(_SHA_ENV, "SHA_SECRET\r\nforged")
    diag.observe(_frame(frame_base, "item/completed", {
        "turnId": _TURN, "item": {"type": "agentMessage", "content": [{"text": "CONTENT_SECRET\r\nforged"}]},
    }))
    diag.observe(_frame(frame_base, "item/agentMessage/delta", {"delta": "DELTA_SECRET\r\nforged"}))
    line = _warning(caplog, diag, req_id="ID_SECRET\r\nforged", prompt="PROMPT_SECRET\r\nforged").getMessage()
    assert " req_id=- release=unknown " in line
    assert all(secret not in line for secret in ("CONTENT_SECRET", "DELTA_SECRET", "SHA_SECRET",
                                                 "ID_SECRET", "PROMPT_SECRET", "forged", "\r", "\n"))


def test_real_driver_commentary_only_turn_emits_empty_result_v2(
    diag: retry.EmptyResultDiagAccumulator, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # The driver emits commentary deltas as chunk.text, so an empty final answer drives this case.
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver()
    started = _decode(driver, "turn/started", turn={"id": _TURN, "status": "inProgress"})
    completed = _decode(
        driver, "item/completed", turnId=_TURN,
        item={"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": ""},
    )
    terminal = _decode(driver, "turn/completed", turn={"id": _TURN, "status": "completed"})
    assert completed is not None
    assert terminal is not None and terminal.is_terminal
    chunks = [chunk for chunk in (started, completed, terminal) if chunk is not None]
    for chunk in chunks:
        diag.observe(chunk)
    has_semantics = any(chunk.text or chunk.tool_calls for chunk in chunks)
    assert not has_semantics
    assert diag.turn_status == "completed"
    assert (diag.item_text_dropped, diag.delta_dropped, diag.item_no_turn) == (0, 0, 0)
    assert diag.last_phase == "final_answer"
    # _warning asserts that ResidentStreamError("empty_result") is raised.
    line = _warning(caplog, diag, has_semantics=has_semantics).getMessage()
    assert {
        "delta_dropped=0", "item_text_dropped=0", "item_no_turn=0", "turn_status=completed",
    } <= set(line.split())
    assert "\r" not in line and "\n" not in line


def test_real_driver_streamed_final_is_not_counted_as_dropped(
    diag: retry.EmptyResultDiagAccumulator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver()
    item = {"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": ""}
    chunks = [
        _decode(driver, "turn/started", turn={"id": _TURN, "status": "inProgress"}),
        _decode(driver, "item/started", turnId=_TURN, item=item),
        _decode(driver, "item/agentMessage/delta", turnId=_TURN, itemId="msg-1", delta="DONE_OK"),
        _decode(driver, "item/completed", turnId=_TURN, item={**item, "text": "DONE_OK"}),
    ]
    for chunk in chunks:
        if chunk is not None:
            diag.observe(chunk)
    assert diag.saw_nonempty_delta
    assert diag.item_text_dropped == 0
