"""Regression tests for commentary opt-out and cross-item XML fallback."""

import json
import logging
import os
import re
from inspect import Parameter, signature
from typing import Literal
from unittest.mock import patch

import pytest

from core.stdio_resident import codex_commentary_policy as commentary_policy
from core import exec_profile_codex_context as codex_context
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_post_call_policy import PostCallPolicy

_MODE_ENV = "BRIDGE_CODEX_COMMENTARY_POLICY_MODE"
_LOGGER = "core.stdio_resident.tool_turn_outcome"
_OPEN, _CLOSE = "<tool_call>", "</tool_call>"
_CALL = '{"name":"read_file","arguments":{"path":"a.py"}}'


def _commentary_member(name: str) -> object:
    if hasattr(commentary_policy, name):
        return getattr(commentary_policy, name)
    return getattr(codex_context, name)


def _call_commentary_api(name: str, mode: object) -> object:
    """Supply inputs to the real policy entry point, leaving unrelated defaults intact."""
    entry_point = _commentary_member(name)
    assert callable(entry_point)
    config = BridgeTurnConfig(mode="active", strict_cross_item_guard=True)
    values: dict[str, object] = {
        "mode": mode, "policy_mode": mode, "commentary_mode": mode, "commentary_policy_mode": mode,
        "backend": "codex", "backend_name": "codex", "provider": "codex",
        "env": os.environ, "environ": os.environ,
        "is_codex": True, "is_codex_backend": True, "emulate_tools": True,
        "has_tools": True, "tools_enabled": True, "tool_schemas": {"read_file": {}},
        "max_item_bytes": config.max_item_bytes, "max_open_items": config.max_open_items,
        "config": config, "turn_config": config, "bridge_config": config,
    }
    args: list[object] = []
    kwargs: dict[str, object] = {}
    for param in signature(entry_point).parameters.values():
        key = param.name
        if param.kind in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD):
            continue
        if key in values:
            value = values[key]
        elif key in {"base", "instructions", "developer_prompt", "base_prompt"} or key.endswith("_instructions"):
            value = "Preserve the developer instructions."
        elif param.default is not Parameter.empty:
            if param.kind is Parameter.POSITIONAL_ONLY:
                args.append(param.default)
            continue
        elif param.annotation in (bool, "bool"):
            value = True
        else:
            pytest.fail(f"{name} requires an unhandled input: {key}")
        if param.kind is Parameter.POSITIONAL_ONLY:
            args.append(value)
        else:
            kwargs[key] = value
    return entry_point(*args, **kwargs)


def _assert_commentary_off(mode: object) -> None:
    tracker_cls = _commentary_member("CommentaryTurnTracker")
    directive = _commentary_member("COMMENTARY_NO_STOP_DIRECTIVE")
    assert isinstance(tracker_cls, type)
    assert isinstance(directive, str) and directive
    with (
        patch.object(ItemXmlFramer, "__init__", autospec=True, side_effect=ItemXmlFramer.__init__) as framer_init,
        patch.object(tracker_cls, "__init__", autospec=True, side_effect=tracker_cls.__init__) as tracker_init,
    ):
        instructions = _call_commentary_api("resolve_developer_instructions", mode)
        assert instructions is None or isinstance(instructions, str)
        assert (instructions or "").count(directive) == 0
        assert _call_commentary_api("select_commentary_tracker", mode) is None
    framer_init.assert_not_called()
    tracker_init.assert_not_called()


def test_commentary_off_and_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    read_mode = _commentary_member("read_commentary_mode")
    assert callable(read_mode)
    monkeypatch.delenv(_MODE_ENV, raising=False)
    unset_mode = read_mode()
    monkeypatch.setenv(_MODE_ENV, "off")
    off_mode = read_mode()
    assert off_mode == "off"
    _assert_commentary_off(off_mode)
    monkeypatch.delenv(_MODE_ENV)
    assert read_mode() == unset_mode
    if unset_mode == "off":
        _assert_commentary_off(unset_mode)


def _bridge(*, strict: bool, mode: Literal["active", "shadow"] = "active") -> LiveToolStreamBridge:
    return LiveToolStreamBridge.from_policy(
        emulate_tools=True,
        sse_writer=None,
        post_call_policy=PostCallPolicy(json_repair_enabled=True),
        config=BridgeTurnConfig(mode=mode, strict_cross_item_guard=strict),
    ).configure_turn_seed("0123456789abcdef")


def _drop_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage() for record in caplog.records
        if record.name == _LOGGER and "xml_tag_dropped" in record.getMessage()
    ]


def _assert_drop(caplog: pytest.LogCaptureFixture, reason: str, *, strict: bool) -> None:
    messages = _drop_messages(caplog)
    assert len(messages) == 1
    assert re.fullmatch(
        rf"xml_tag_dropped drop_reason={reason} strict_guard={strict} multiple_items=(?:True|False) "
        r"post_close=(?:True|False) seed=01234567 candidates=\d+",
        messages[0],
    )


@pytest.mark.parametrize("strict", [False, True], ids=["legacy", "strict"])
@pytest.mark.parametrize(
    "payload",
    [
        _CALL + "}",
        _CALL[:-1] + ",}",
        _CALL[:-2] + ",}}",
        "\n```json\n" + _CALL + "\n```\n",
        '{"function":' + _CALL + "}",
    ],
    ids=["extra-brace", "object-comma", "arguments-comma", "markdown-fence", "function-wrapper"],
)
def test_single_closed_item_repair(payload: str, strict: bool, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    bridge = _bridge(strict=strict)
    bridge.on_sse_event("content", _OPEN + payload + _CLOSE, item_id="m1")
    bridge.close_item("m1")
    result = bridge.finalize()
    if strict:
        assert len(result.tool_calls) == 1
        function = result.tool_calls[0].function
        assert function.name == "read_file"
        assert json.loads(function.arguments) == {"path": "a.py"}
        assert not _drop_messages(caplog)
    else:
        assert not result.tool_calls
        _assert_drop(caplog, "legacy_close_block", strict=False)


@pytest.mark.parametrize("case", ["open-at-close", "post-close", "two-items", "split-tag"])
def test_strict_guard_drops_cross_item_glue(case: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    bridge = _bridge(strict=True)
    if case == "open-at-close":
        bridge.on_sse_event("content", _OPEN + _CALL, item_id="m1")
        bridge.close_item("m1")
    elif case == "post-close":
        bridge.on_sse_event("content", _OPEN + _CALL + "}" + _CLOSE, item_id="m1")
        bridge.close_item("m1")
        bridge.on_sse_event("content", "\nAfter the close.")
    elif case == "two-items":
        bridge.on_sse_event("content", _OPEN + _CALL, item_id="m1")
        bridge.on_sse_event("content", _CLOSE, item_id="m2")
    else:
        bridge.on_sse_event("content", "<tool_", item_id="m1")
        bridge.close_item("m1")
        bridge.on_sse_event("content", "call>" + _CALL + _CLOSE)
    result = bridge.finalize()
    assert not result.tool_calls
    assert bridge.finalize() is result
    _assert_drop(caplog, "cross_item_glue", strict=True)


def test_shadow_checks_glue_without_emitting_drop(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    bridge = _bridge(strict=True, mode="shadow")
    bridge.on_sse_event("content", _OPEN, item_id="m1")
    bridge.close_item("m1")
    bridge.on_sse_event("content", _CALL + _CLOSE, item_id="m2")
    assert len(bridge.finalize().tool_calls) == 1
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.shadow_mismatch
    assert not _drop_messages(caplog)
