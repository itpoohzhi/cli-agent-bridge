"""Unit and adversarial tests for the native event audit and strict slip policy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.agy_native_tools_slip_policy import (
    SlipInput,
    audit_turn_native_slip,
    evaluate_native_tools_slip,
    evaluate_native_tools_slip_strict,
)
from core.bridge_native_event_audit import (
    ALLOWED_ATTACHMENT_TOOLS,
    WRITE_NATIVE_TOOLS,
    NativeAuditInput,
    audit_native_events,
)

WRITE_TOOL = "write_to_file"
VIEW_TOOL = "view_file"
REQUEST_ID = "req-w14-audit"

WRITE_CASES = [
    pytest.param("", 0, "empty_write", id="empty_write"),
    pytest.param("All done.", 0, "text_plus_write", id="text_plus_write"),
    pytest.param("", 1, "call_plus_write", id="call_plus_write"),
]


def _audit_input(**overrides: object) -> NativeAuditInput:
    values: dict[str, object] = {
        "emulate_tools": True,
        "tool_events": 1,
        "native_tool_names": (WRITE_TOOL,),
        "request_id": REQUEST_ID,
    }
    values.update(overrides)
    return NativeAuditInput(**values)


def _slip_input(**overrides: object) -> SlipInput:
    values: dict[str, object] = {
        "emulate_tools": True,
        "has_attachments": False,
        "zero_canon": False,
        "state": "ok",
        "rc": 0,
        "text": "",
        "tool_calls_count": 0,
        "tool_events": 1,
        "err": "",
        "stderr_tail": "",
        "stream_committed": False,
        "retry_attempt": 0,
        "native_tool_names": (WRITE_TOOL,),
    }
    values.update(overrides)
    return SlipInput(**values)


def _turn(*, text: str, names: tuple[str, ...]) -> tuple[SimpleNamespace, SimpleNamespace]:
    ctx = SimpleNamespace(
        emulate_tools=True,
        has_attachments=False,
        zero_canon=False,
        request_id=REQUEST_ID,
        stream_committed=False,
        retry_attempt=0,
    )
    result = SimpleNamespace(
        state="ok",
        rc=0,
        text=text,
        tool_calls=[],
        tool_calls_count=0,
        tool_events=len(names),
        native_tool_names=names,
        err="",
        stderr_tail="",
        stream_committed=False,
        request_id=REQUEST_ID,
    )
    return ctx, result


def test_tool_sets_are_disjoint_and_cover_known_names() -> None:
    assert WRITE_TOOL in WRITE_NATIVE_TOOLS
    assert VIEW_TOOL in ALLOWED_ATTACHMENT_TOOLS
    assert not set(WRITE_NATIVE_TOOLS) & set(ALLOWED_ATTACHMENT_TOOLS)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"text": "All done."},
        {"tool_calls_count": 2},
        {"auto_denied_marker": True},
        {"native_tool_names": ("mystery_native_tool",)},
        {"has_attachments": True, "native_tool_names": (VIEW_TOOL, WRITE_TOOL)},
    ],
)
def test_strict_disabled_is_always_clean(overrides: dict[str, object]) -> None:
    inp = _audit_input(**overrides)
    for verdict in (audit_native_events(inp), audit_native_events(inp, strict_enabled=False)):
        assert verdict.slipped is False
        assert verdict.event_class == "clean"


@pytest.mark.parametrize("gate", [{"emulate_tools": False}, {"zero_canon": True}])
@pytest.mark.parametrize("text", ["", "All done."])
def test_out_of_scope_turns_are_clean_even_with_writes(
    gate: dict[str, object], text: str
) -> None:
    verdict = audit_native_events(_audit_input(text=text, **gate), strict_enabled=True)
    assert verdict.slipped is False
    assert verdict.event_class == "clean"


@pytest.mark.parametrize(("text", "calls", "event_class"), WRITE_CASES)
def test_write_slips_are_classified_and_correlated(
    text: str, calls: int, event_class: str
) -> None:
    inp = _audit_input(text=text, tool_calls_count=calls)
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is True
    assert verdict.event_class == event_class
    assert tuple(verdict.disallowed_tools) == (WRITE_TOOL,)
    assert verdict.request_id == REQUEST_ID


@pytest.mark.parametrize("tool_name", sorted(WRITE_NATIVE_TOOLS))
def test_every_registered_write_tool_is_caught(tool_name: str) -> None:
    inp = _audit_input(text="looks fine", native_tool_names=(tool_name,))
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is True
    assert tool_name in verdict.disallowed_tools


def test_request_ids_do_not_leak_between_audits() -> None:
    first = audit_native_events(_audit_input(request_id="req-a"), strict_enabled=True)
    second = audit_native_events(_audit_input(request_id="req-b"), strict_enabled=True)
    assert (first.request_id, second.request_id) == ("req-a", "req-b")


def test_plain_text_turn_is_clean_under_strict() -> None:
    inp = _audit_input(text="hello", tool_events=0, native_tool_names=())
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is False
    assert verdict.event_class == "clean"


def test_auto_denied_marker_sets_event_class() -> None:
    inp = _audit_input(auto_denied_marker=True, tool_events=0, native_tool_names=())
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.event_class == "auto_denied"


def test_attachment_view_is_allowed() -> None:
    inp = _audit_input(has_attachments=True, native_tool_names=(VIEW_TOOL,))
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is False
    assert verdict.event_class == "allowed_attachment"


def test_attachment_does_not_hide_a_write() -> None:
    inp = _audit_input(
        has_attachments=True, tool_events=2, native_tool_names=(VIEW_TOOL, WRITE_TOOL)
    )
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is True
    assert WRITE_TOOL in verdict.disallowed_tools


def test_unknown_native_tool_is_a_slip() -> None:
    inp = _audit_input(native_tool_names=("mystery_native_tool",))
    verdict = audit_native_events(inp, strict_enabled=True)
    assert verdict.slipped is True
    assert verdict.event_class == "unknown_native_event"


def test_log_fields_correlate_without_leaking_text() -> None:
    secret = "PRIVATE-TURN-TEXT"
    verdict = audit_native_events(_audit_input(text=secret), strict_enabled=True)
    fields = verdict.to_log_fields()
    assert isinstance(fields, dict)
    assert all(isinstance(key, str) for key in fields)
    assert "text_plus_write" in fields.values()
    assert REQUEST_ID in fields.values()
    assert secret not in repr(fields)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"text": "All done."},
        {"tool_calls_count": 1},
        {"text": "hello", "tool_events": 0, "native_tool_names": ()},
        {"emulate_tools": False},
        {"zero_canon": True},
        {"has_attachments": True, "native_tool_names": (VIEW_TOOL,)},
        {"stream_committed": True},
        {"retry_attempt": 1},
    ],
)
def test_non_strict_policy_matches_baseline(overrides: dict[str, object]) -> None:
    inp = _slip_input(**overrides)
    baseline = evaluate_native_tools_slip(inp, enabled=True)
    actual = evaluate_native_tools_slip_strict(inp, enabled=True, strict_audit=False)
    assert actual == baseline


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"text": "All done."}, id="text_plus_write"),
        pytest.param({"tool_calls_count": 1}, id="call_plus_write"),
    ],
)
def test_strict_policy_catches_writes_masked_by_output(payload: dict[str, object]) -> None:
    write_turn = _slip_input(**payload)
    clean_turn = _slip_input(tool_events=0, native_tool_names=(), **payload)

    def evaluate(inp: SlipInput, strict: bool) -> object:
        return evaluate_native_tools_slip_strict(
            inp, enabled=True, strict_audit=strict, request_id=REQUEST_ID
        )

    caught = evaluate(write_turn, True)
    assert caught != evaluate(clean_turn, True)
    assert caught != evaluate(write_turn, False)


def test_audit_turn_reports_write_slip() -> None:
    ctx, result = _turn(text="All done.", names=(WRITE_TOOL,))
    reason = audit_turn_native_slip(ctx, result)
    assert isinstance(reason, str)
    assert reason


def test_audit_turn_is_silent_on_clean_turn() -> None:
    ctx, result = _turn(text="hello", names=())
    assert audit_turn_native_slip(ctx, result) == ""
