"""Policy snapshot injection on the live resident tool stream."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.recovery_flags import POST_CALL_CUTOFF_FLAG_ENV, TOOL_JSON_REPAIR_FLAG_ENV
from core.stdio_resident import tool_turn_outcome
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge, mint_turn_call_id
from core.stdio_resident.turn_error_sse import build_turn_error
from core.tool_emulation import LiveParserError
from core.tool_post_call_policy import EchoPolicyMode, PostCallPolicy


_BROKEN_CALL = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}"</tool_call>'
_FIRST_CALL = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'
_SECOND_CALL = '<tool_call>{"name":"write_file","arguments":{"path":"b.py"}}</tool_call>'


@pytest.fixture
def hub_repair_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    config = tmp_path / "hub.json"
    _ = config.write_text(json.dumps({TOOL_JSON_REPAIR_FLAG_ENV: True, POST_CALL_CUTOFF_FLAG_ENV: False}))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(config))
    reader = Mock(wraps=tool_turn_outcome.read_tool_json_repair_enabled_ssot)
    monkeypatch.setattr(tool_turn_outcome, "read_tool_json_repair_enabled_ssot", reader)
    return reader


def test_default_policy_reads_hub_and_repairs_json(hub_repair_reader: Mock) -> None:
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=None)
    hub_repair_reader.assert_called_once_with()

    assert bridge.on_sse_event("content", _BROKEN_CALL)
    calls = bridge.finalize().tool_calls
    assert [(call.function.name, json.loads(call.function.arguments)) for call in calls] == [
        ("read_file", {"path": "a.py"}),
    ]


@pytest.mark.parametrize("via_constructor", [True, False], ids=["from_policy", "setter"])
def test_injected_snapshot_takes_precedence(hub_repair_reader: Mock, via_constructor: bool) -> None:
    policy = PostCallPolicy(
        json_repair_enabled=False,
        cutoff_enabled=True,
        tail_scan_enabled=True,
        envelope_normalization_enabled=True,
        envelope_conflict_guard_enabled=False,
        echo_dedup_mode=EchoPolicyMode.ACTIVE,
        diagnostic_window_chars=64,
        diagnostic_redact_margin_chars=1024,
    )
    if via_constructor:
        bridge = LiveToolStreamBridge.from_policy(
            emulate_tools=True,
            sse_writer=None,
            post_call_policy=policy,
        )
        hub_repair_reader.assert_not_called()
    else:
        bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=None)
        hub_repair_reader.assert_called_once_with()
        hub_repair_reader.reset_mock()
        bridge.configure_post_call_policy(policy)

    normalizer = bridge._normalizer
    assert normalizer is not None
    assert normalizer._post_call_policy is policy
    with pytest.raises(LiveParserError):
        _ = bridge.on_sse_event("content", _BROKEN_CALL)
        _ = bridge.finalize()
    hub_repair_reader.assert_not_called()


@pytest.mark.parametrize("tail_scan_enabled", [False, True])
def test_live_bridge_tail_scan_controls_second_call(tail_scan_enabled: bool) -> None:
    bridge = LiveToolStreamBridge.from_policy(
        emulate_tools=True,
        sse_writer=None,
        post_call_policy=PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=tail_scan_enabled),
    )
    assert bridge.on_sse_event("content", _FIRST_CALL)
    assert bridge.on_sse_event("content", "ok </tool_call> tail ")

    if not tail_scan_enabled:
        with pytest.raises(LiveParserError, match="unexpected service tag: tool_call") as caught:
            _ = bridge.on_sse_event("content", _SECOND_CALL)
            _ = bridge.finalize()
        assert build_turn_error(caught.value).status == 502
        return

    assert bridge.on_sse_event("content", _SECOND_CALL)
    result = bridge.finalize()
    assert result.text == ""
    assert [(call.function.name, json.loads(call.function.arguments)) for call in result.tool_calls] == [
        ("read_file", {"path": "a.py"}),
        ("write_file", {"path": "b.py"}),
    ]


def test_constructor_accepts_turn_seed_with_deterministic_call_ids(hub_repair_reader: Mock) -> None:
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=None, turn_seed="seed-1")
    hub_repair_reader.assert_called_once_with()
    assert bridge.on_sse_event("content", _FIRST_CALL)
    calls = bridge.finalize().tool_calls
    assert [call.id for call in calls] == [mint_turn_call_id("seed-1", 0)]
