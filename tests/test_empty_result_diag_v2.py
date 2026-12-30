import logging
from types import SimpleNamespace

import pytest

from core.request_retry_resident import (
    EmptyResultDiagAccumulator,
    check_empty_terminal,
    diag_v2_enabled,
)
from core.runtime_build_info import GIT_SHA_ENV
from core.stdio_resident.runtime_types import ResidentStreamError

MODEL = "test/resident-model"
LOGGER = "core.request_retry_resident"
DIAG_FLAG = "BRIDGE_EMPTY_RESULT_DIAG_V2"
DETECTION_FLAG = "_retry_empty_result_detection_enabled"


@pytest.fixture
def v2_diag(monkeypatch):
    monkeypatch.setenv(DIAG_FLAG, "on")


def _accumulate(*events, text="", reasoning=None, usage=None):
    acc = EmptyResultDiagAccumulator(model=MODEL)
    if not events:
        acc.observe(SimpleNamespace(text=text, usage=usage, raw=None))
    for event in events:
        acc.observe(
            SimpleNamespace(text=text, reasoning=reasoning, usage=usage, raw=event)
        )
    return acc


def _empty_warning(caplog, acc, **context_fields):
    context = {DETECTION_FLAG: True, **context_fields}
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with pytest.raises(ResidentStreamError) as exc_info:
            check_empty_terminal(context, False, diag=acc.snapshot())

    assert exc_info.value.code == "empty_result"
    records = [record for record in caplog.records if record.name == LOGGER]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    return records[0].getMessage()


def _fields(line):
    prefix, *fields = line.split()
    assert prefix == "resident_empty_result_diag"
    return dict(field.split("=", 1) for field in fields)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("off", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("enabled", False),
        ("1", True),
        ("true", True),
        ("on", True),
        ("yes", True),
        ("  YeS  ", True),
    ],
)
def test_diag_v2_enabled(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(DIAG_FLAG, raising=False)
        env = {}
    else:
        monkeypatch.setenv(DIAG_FLAG, value)
        env = {DIAG_FLAG: value}

    assert diag_v2_enabled() is expected
    assert diag_v2_enabled(env) is expected


def test_diag_v2_enabled_explicit_empty_mapping_ignores_environment(monkeypatch):
    monkeypatch.setenv(DIAG_FLAG, "on")

    assert diag_v2_enabled() is True
    assert diag_v2_enabled({}) is False


@pytest.mark.parametrize("flag_value", [None, "off"], ids=["unset", "off"])
def test_empty_result_diag_legacy_exact_format(monkeypatch, caplog, flag_value):
    if flag_value is None:
        monkeypatch.delenv(DIAG_FLAG, raising=False)
    else:
        monkeypatch.setenv(DIAG_FLAG, flag_value)

    acc = _accumulate(
        {"kind": "suppressed_native_tool_blocked"},
        {
            "method": "item/completed",
            "params": {
                "turnId": "turn-1",
                "item": {"type": "agentMessage", "phase": "commentary"},
            },
        },
        reasoning="private reasoning",
    )

    assert _empty_warning(caplog, acc) == (
        f"resident_empty_result_diag model={MODEL} reasoning=True "
        "blocked_native_tools=1 items=1 last_phase=commentary"
    )


def test_empty_result_diag_v2_counts_content_dropped_from_empty_text(v2_diag, caplog):
    acc = _accumulate(
        {
            "method": "item/completed",
            "params": {
                "turnId": "turn-1",
                "item": {
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "content": [{"type": "text", "text": "undecoded content"}],
                },
            },
        },
        text="",
    )

    fields = _fields(_empty_warning(caplog, acc))
    assert fields["text_len"] == "0"
    assert fields["content_parts"] == "1"
    assert fields["delta_dropped"] == "1"
    assert fields["delta_seen"] == "0"
    assert fields["last_phase"] == "final_answer"


def test_empty_result_diag_v2_logs_no_content_or_line_breaks(
    v2_diag, monkeypatch, caplog
):
    secret = "SECRET_TEXT_DO_NOT_LOG"
    monkeypatch.setenv(GIT_SHA_ENV, "build\r\n123")
    acc = _accumulate(
        {
            "method": "item/completed",
            "params": {"item": {"type": "custom\r\nitem"}},
        },
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "agentMessage",
                    "text": secret,
                    "content": [{"type": "text", "text": secret}],
                },
            },
        },
        {
            "method": "turn/completed",
            "params": {"turn": {"status": "completed\r\nforged"}},
        },
        reasoning=secret,
    )

    line = _empty_warning(caplog, acc, _request_id="req\r\n42")
    assert "\r" not in line
    assert "\n" not in line
    assert secret not in line
    fields = _fields(line)
    assert fields["req_id"] == "req42"
    assert fields["release"] == "build123"
    assert fields["item_types"] == "other,agentMessage"
    assert fields["turn_status"] == "unknown"


def test_empty_result_diag_v2_counts_items_without_turn(v2_diag, caplog):
    acc = _accumulate(
        {
            "method": "item/completed",
            "params": {"turnId": "turn-1", "item": {"type": "reasoning"}},
        },
        {"method": "item/completed", "params": {"item": {"type": "customType"}}},
        {
            "method": "item/completed",
            "params": {"turnId": None, "item": {"type": "anotherCustomType"}},
        },
    )

    fields = _fields(_empty_warning(caplog, acc))
    assert fields["items"] == "3"
    assert fields["item_no_turn"] == "2"
    assert fields["item_types"] == "reasoning,other"


@pytest.mark.parametrize(
    ("delta", "saw_nonempty_delta"),
    [("", False), (None, False), ("answer", True), (" ", True)],
    ids=["empty", "none", "answer", "space"],
)
def test_empty_result_diag_v2_counts_deltas(v2_diag, caplog, delta, saw_nonempty_delta):
    acc = _accumulate(
        {"method": "item/agentMessage/delta", "params": {"delta": delta}},
        text="",
    )

    fields = _fields(_empty_warning(caplog, acc))
    assert fields["delta_seen"] == "1"
    assert fields["saw_nonempty_delta"] == str(saw_nonempty_delta)


def test_empty_result_diag_v2_counts_text_before_trimming(v2_diag, caplog):
    acc = _accumulate(text="   ")

    assert _fields(_empty_warning(caplog, acc))["text_len"] == "3"


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, -1),
        ({}, -1),
        ({"output_tokens": 42}, 42),
        ({"completion_tokens": 17}, 17),
        ({"output_tokens": 42, "completion_tokens": 17}, 42),
    ],
    ids=["none", "empty-mapping", "output-tokens", "completion-tokens", "both"],
)
def test_empty_result_diag_v2_reports_output_tokens(v2_diag, caplog, usage, expected):
    acc = _accumulate(usage=usage)

    assert _fields(_empty_warning(caplog, acc))["out_tok"] == str(expected)


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        ({}, "none"),
        ({"status": "completed"}, "completed"),
        ({"status": "failed"}, "failed"),
        ({"status": "cancelled"}, "cancelled"),
        ({"status": "incomplete"}, "incomplete"),
        ({"status": "interrupted"}, "interrupted"),
        ({"status": "custom-status"}, "unknown"),
    ],
)
def test_empty_result_diag_v2_reports_turn_status(v2_diag, caplog, turn, expected):
    acc = _accumulate({"method": "turn/completed", "params": {"turn": turn}})

    assert _fields(_empty_warning(caplog, acc))["turn_status"] == expected


@pytest.mark.parametrize(
    ("context", "has_semantics"),
    [
        ({DETECTION_FLAG: True}, True),
        ({DETECTION_FLAG: False}, False),
        ({"_request_id": "req-42"}, False),
        (None, False),
    ],
    ids=["has-semantics", "disabled", "flag-unset", "no-context"],
)
def test_empty_result_diag_ignored(v2_diag, caplog, context, has_semantics):
    acc = _accumulate()

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        check_empty_terminal(context, has_semantics, diag=acc.snapshot())

    assert not [record for record in caplog.records if record.name == LOGGER]
