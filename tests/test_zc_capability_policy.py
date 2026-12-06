"""Проверки безусловного доменного барьера возможностей Zero-Canon."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from email.message import Message
from types import MappingProxyType
from typing import Any

import pytest

from core.zc_tools_request_policy import (
    ZC_CAPABILITY_FORBIDDEN_CODE,
    ZC_TOOLS_FORBIDDEN_CODE,
    ToolsFacts,
    ZcToolsDecision,
    decide_zc_tools,
    read_tools_facts,
    sanitize_toolless_payload,
)


def _decision(payload: Mapping[str, Any]) -> ZcToolsDecision:
    return decide_zc_tools(True, read_tools_facts(payload))


@pytest.mark.parametrize("key", ("agent_tools", "emulate_tools"))
@pytest.mark.parametrize("value", (True, 0, 1, "false", "", [], {}, (), 0.0))
@pytest.mark.parametrize("nested", (False, True))
def test_native_selector_rejects_active_or_ambiguous_value(
    key: str, value: Any, nested: bool
) -> None:
    payload = {key: value}
    decision = _decision({"extra_body": payload} if nested else payload)
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE
    assert decision.strip_keys == ()


@pytest.mark.parametrize("key", ("agent_tools", "emulate_tools"))
@pytest.mark.parametrize("value", (False, None))
def test_native_selector_inactive_residue_is_removed(key: str, value: Any) -> None:
    payload = {key: value, "model": "test"}
    decision = _decision(payload)
    assert decision.allow
    assert decision.code is None
    assert decision.strip_keys == (key,)
    assert sanitize_toolless_payload(payload, decision.strip_keys) == {"model": "test"}


@pytest.mark.parametrize(
    "value", ("", " ", "low", "medium", "high", "full", "auto", "false", False, True, 0, [], {})
)
@pytest.mark.parametrize("nested", (False, True))
def test_autonomy_rejects_active_or_ambiguous_value(value: Any, nested: bool) -> None:
    payload = {"autonomy": value}
    decision = _decision({"extra_body": payload} if nested else payload)
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE


@pytest.mark.parametrize("value", (None, "off", "OFF", " Off\t", "\noFf "))
def test_autonomy_off_is_removed(value: Any) -> None:
    decision = _decision({"autonomy": value})
    assert decision.allow
    assert decision.strip_keys == ("autonomy",)


@pytest.mark.parametrize(
    "headers",
    (
        {"X-Exec-Profile": ""},
        {"x-exec-profile": "ro"},
        {"X-EXEC-PROFILE": None},
        {"x-Exec-Profile": "invalid"},
        [("X-Exec-Profile", "coder"), ("X-Exec-Profile", "coder")],
        [("other", "a"), ("x-exec-profile", "")],
    ),
)
def test_exec_header_presence_rejects(
    headers: Mapping[str, Any] | Sequence[tuple[str, str]],
) -> None:
    facts = read_tools_facts({}, headers)
    assert facts.exec_profile_header_present
    for payload in (None, {}):
        decision = decide_zc_tools(True, facts, payload)
        assert not decision.allow
        assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE


def test_duplicate_http_message_headers_are_detected() -> None:
    headers = Message()
    headers["X-Exec-Profile"] = ""
    headers["X-Exec-Profile"] = "coder"
    assert read_tools_facts({}, headers).exec_profile_header_present


@pytest.mark.parametrize("headers", (None, {}, [], {"X-Review-Profile": "Zero-Canon"}))
def test_unrelated_or_absent_headers_are_allowed(
    headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None,
) -> None:
    assert decide_zc_tools(True, read_tools_facts({}, headers)).allow


@pytest.mark.parametrize("nested", (False, True))
@pytest.mark.parametrize(
    "value", ("standard", "", "Zero_Canon", "coder", None, False, [], {})
)
def test_review_override_cannot_disable_zc(nested: bool, value: Any) -> None:
    override = {"review_profile": value}
    payload = {"extra_body": override} if nested else override
    decision = _decision(payload)
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE


@pytest.mark.parametrize("value", ("Zero-Canon", "zero-canon", " ZERO-CANON\t"))
def test_matching_review_overrides_allowed(value: str) -> None:
    payload = {"review_profile": value, "extra_body": {"review_profile": value}}
    assert _decision(payload).allow


@pytest.mark.parametrize("value", ([], "", "cwd", 0, False, True, ()))
def test_malformed_extra_body_rejects(value: Any) -> None:
    decision = _decision({"extra_body": value})
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE


@pytest.mark.parametrize("value", (None, {}))
def test_empty_extra_body_allowed(value: Any) -> None:
    assert _decision({"extra_body": value}).allow


@pytest.mark.parametrize("cwd", ("/private/repo", None, False, [], {"poison": True}))
def test_cwd_is_removed_without_mutating_caller(cwd: Any) -> None:
    payload = {
        "cwd": cwd,
        "agent_tools": False,
        "emulate_tools": None,
        "autonomy": "OFF",
        "extra_body": {"cwd": cwd, "review_profile": "Zero-Canon", "keep": [1]},
        "messages": [],
    }
    before = deepcopy(payload)
    decision = _decision(payload)
    assert decision.allow
    assert set(decision.strip_keys) == {
        "cwd",
        "agent_tools",
        "emulate_tools",
        "autonomy",
    }
    assert decision.strip_extra_body_keys == ("cwd",)
    cleaned = sanitize_toolless_payload(
        payload, decision.strip_keys, decision.strip_extra_body_keys
    )
    assert cleaned == {
        "extra_body": {"review_profile": "Zero-Canon", "keep": [1]},
        "messages": [],
    }
    assert payload == before
    assert cleaned is not payload
    assert cleaned["extra_body"] is not payload["extra_body"]


def test_sanitizer_supports_readonly_nested_mappings() -> None:
    extra = MappingProxyType({"cwd": "/repo", "keep": "value"})
    payload = MappingProxyType({"extra_body": extra, "cwd": "/repo"})
    assert sanitize_toolless_payload(payload, ("cwd",), ("cwd",)) == {
        "extra_body": {"keep": "value"}
    }
    assert extra["cwd"] == "/repo"
    assert sanitize_toolless_payload(payload, ("extra_body",), ("cwd",)) == {
        "cwd": "/repo"
    }


@pytest.mark.parametrize(
    "key", ("agent_tools", "emulate_tools", "autonomy", "extra_body")
)
def test_explicit_payload_cannot_bypass_facts(key: str) -> None:
    decision = decide_zc_tools(True, read_tools_facts({}), {key: True})
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE
    assert not decide_zc_tools(True, read_tools_facts({key: True}), {}).allow


def test_explicit_payload_supplies_cwd_cleanup() -> None:
    payload = {"cwd": "/repo", "extra_body": {"cwd": "/repo"}}
    decision = decide_zc_tools(True, read_tools_facts({}), payload)
    assert decision.allow
    assert decision.strip_keys == ("cwd",)
    assert decision.strip_extra_body_keys == ("cwd",)


@pytest.mark.parametrize("key", ("tools", "tool_choice", "functions", "function_call"))
def test_legacy_tools_error_has_priority(key: str) -> None:
    payload = {key: True, "agent_tools": True, "extra_body": False}
    facts = read_tools_facts(payload, {"X-Exec-Profile": "coder"})
    assert decide_zc_tools(True, facts).code == ZC_TOOLS_FORBIDDEN_CODE
    assert (
        decide_zc_tools(True, read_tools_facts({}), payload).code
        == ZC_TOOLS_FORBIDDEN_CODE
    )


@pytest.mark.parametrize("profile_active", (False, True))
def test_old_positional_constructors_remain_valid(profile_active: bool) -> None:
    facts = ToolsFacts(False, False, "absent", False, False, "absent")
    decision = decide_zc_tools(profile_active, facts)
    assert decision.allow
    assert decision.strip_extra_body_keys == ()
    assert ZcToolsDecision(True, None, (), "legacy").strip_extra_body_keys == ()


@pytest.mark.parametrize(
    "payload",
    (
        {"agent_tools": True, "emulate_tools": True, "autonomy": "high"},
        {"extra_body": "invalid", "review_profile": False},
        {"cwd": "/repo", "extra_body": {"cwd": "/repo"}},
        {"tools": True},
    ),
)
def test_standard_remains_passthrough(payload: dict[str, Any]) -> None:
    before = deepcopy(payload)
    facts = read_tools_facts(payload, {"X-Exec-Profile": "direct-full"})
    decision = decide_zc_tools(False, facts, payload)
    assert decision == ZcToolsDecision(True, None, (), "standard_profile")
    assert payload == before


@pytest.mark.parametrize("emulate_tools", (False, None))
def test_combined_inactive_fields_are_stripped(emulate_tools: Any) -> None:
    payload: dict[str, Any] = {
        "tools": [],
        "tool_choice": "none",
        "functions": None,
        "function_call": None,
        "agent_tools": False,
        "emulate_tools": emulate_tools,
        "autonomy": "off",
        "cwd": "/repo",
    }
    payload["extra_body"] = {**payload, "keep": True}
    before = deepcopy(payload)
    decision = _decision(payload)
    assert decision.allow
    assert decision.code is None
    assert set(decision.strip_keys) == set(payload) - {"extra_body"}
    assert set(decision.strip_extra_body_keys) == set(payload) - {"extra_body"}
    assert sanitize_toolless_payload(
        payload, decision.strip_keys, decision.strip_extra_body_keys
    ) == {"extra_body": {"keep": True}}
    assert payload == before


def test_combined_capabilities_reject_without_legacy_tools() -> None:
    payload = {
        "agent_tools": True,
        "emulate_tools": True,
        "autonomy": "high",
        "extra_body": {"review_profile": "standard", "cwd": "/repo"},
    }
    facts = read_tools_facts(payload, [("X-Exec-Profile", "coder")])
    decision = decide_zc_tools(True, facts)
    assert not decision.allow
    assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE


def test_frozen_facts_can_express_exec_header_presence() -> None:
    facts = ToolsFacts(
        False, False, "absent", False, False, "absent", exec_profile_header_present=True
    )
    assert decide_zc_tools(True, facts).code == ZC_CAPABILITY_FORBIDDEN_CODE


@pytest.mark.parametrize(
    "nested",
    (
        {"tools": [{}]}, {"tools": True}, {"tools": [None]},
        {"tool_choice": "required"}, {"tool_choice": {"name": "run"}},
        {"tool_choice": True}, {"tools": [{}], "tool_choice": "auto"},
        {"functions": [{}]}, {"functions": True}, {"functions": [None]},
        {"function_call": {"name": "run"}}, {"function_call": True},
        {"functions": [{}], "function_call": "auto"},
    ),
)
def test_nested_active_or_invalid_legacy_tools_reject(nested: dict[str, Any]) -> None:
    payload = {"extra_body": nested}
    facts = read_tools_facts(payload)
    assert facts.capability_forbidden
    for decision in (decide_zc_tools(True, facts), decide_zc_tools(True, read_tools_facts({}), payload)):
        assert not decision.allow
        assert decision.code == ZC_CAPABILITY_FORBIDDEN_CODE
