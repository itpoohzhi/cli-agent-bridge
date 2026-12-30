"""Regression tests for commentary opt-out and cross-item XML fallback."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from core.stdio_resident import codex_commentary_policy as commentary_policy
from core.stdio_resident.cross_item_guard import STRICT_CROSS_ITEM_GUARD_ENV
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_post_call_policy import PostCallPolicy

_MODE_ENV = commentary_policy.COMMENTARY_POLICY_ENV
_LOGGER = "core.stdio_resident.tool_turn_outcome"
_OPEN, _CLOSE = "<tool_call>", "</tool_call>"
_CALL = '{"name":"read_file","arguments":{"path":"a.py"}}'
_INVOKE_READ = '<invoke name="read_file"><parameter name="path">a.py</parameter></invoke>'


def _assert_commentary_off() -> None:
    base = "Preserve the developer instructions."
    with (
        patch.object(ItemXmlFramer, "__init__", autospec=True, side_effect=ItemXmlFramer.__init__) as framer_init,
        patch.object(
            commentary_policy.CommentaryTurnTracker,
            "__init__",
            autospec=True,
            side_effect=commentary_policy.CommentaryTurnTracker.__init__,
        ) as tracker_init,
    ):
        instructions = commentary_policy.resolve_developer_instructions(base)
        assert instructions == base
        assert commentary_policy.COMMENTARY_NO_STOP_DIRECTIVE not in instructions
        assert commentary_policy.select_commentary_tracker() is None
    framer_init.assert_not_called()
    tracker_init.assert_not_called()


def test_commentary_off_and_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_MODE_ENV, raising=False)
    unset_mode = commentary_policy.read_commentary_mode()
    assert unset_mode == "off"
    _assert_commentary_off()

    monkeypatch.setenv(_MODE_ENV, "off")
    assert commentary_policy.read_commentary_mode() == "off"
    _assert_commentary_off()


def test_commentary_enforce_positive_control(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_MODE_ENV, "enforce")
    assert commentary_policy.read_commentary_mode() == "enforce"
    instructions = commentary_policy.resolve_developer_instructions("Base.")
    assert commentary_policy.COMMENTARY_NO_STOP_DIRECTIVE in instructions
    assert isinstance(
        commentary_policy.select_commentary_tracker(),
        commentary_policy.CommentaryTurnTracker,
    )


def _bridge(
    *,
    strict: bool,
    mode: Literal["active", "shadow"] = "active",
    max_open_items: int = 128,
) -> LiveToolStreamBridge:
    return LiveToolStreamBridge.from_policy(
        emulate_tools=True,
        sse_writer=None,
        post_call_policy=PostCallPolicy(json_repair_enabled=True),
        config=BridgeTurnConfig(
            mode=mode,
            max_open_items=max_open_items,
            strict_cross_item_guard=strict,
        ),
    ).configure_turn_seed("0123456789abcdef")


def _drop_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == _LOGGER and "xml_tag_dropped" in record.getMessage()
    ]


def _assert_drop(
    caplog: pytest.LogCaptureFixture,
    reason: str,
    *,
    strict: bool,
    candidates: int | None = None,
) -> None:
    messages = _drop_messages(caplog)
    assert len(messages) == 1
    cand_pat = str(candidates) if candidates is not None else r"[1-9]\d*"
    assert re.fullmatch(
        rf"xml_tag_dropped drop_reason={reason} strict_guard={strict} multiple_items=(?:True|False) "
        rf"post_close=(?:True|False) seed=01234567 candidates={cand_pat}",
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
        _assert_drop(caplog, "legacy_close_block", strict=False, candidates=1)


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
    if case == "open-at-close":
        if _drop_messages(caplog):
            _assert_drop(caplog, "cross_item_glue", strict=True, candidates=1)
    else:
        _assert_drop(caplog, "cross_item_glue", strict=True, candidates=1)


def test_strict_guard_silent_on_zero_candidate_fenced_tag(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    bridge = _bridge(strict=True)
    bridge.on_sse_event("content", "```\n<tool_call>example\n```\n", item_id="m1")
    bridge.close_item("m1")
    bridge.on_sse_event("content", "Done.", item_id="m2")
    result = bridge.finalize()
    assert not result.tool_calls
    assert not _drop_messages(caplog)


@pytest.mark.parametrize("mode", ["active", "shadow"])
def test_strict_guard_preserves_invoke_only_multi_item(
    mode: Literal["active", "shadow"],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_LIVE_INVOKE_NORMALIZATION_ENABLED", "1")
    caplog.set_level(logging.INFO, logger=_LOGGER)
    bridge = _bridge(strict=True, mode=mode)
    bridge.on_sse_event("content", "Checking repository files.\n", item_id="m1")
    bridge.close_item("m1")
    bridge.on_sse_event("content", _INVOKE_READ, item_id="m2")
    bridge.close_item("m2")
    result = bridge.finalize()
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].function.name == "read_file"
    assert json.loads(result.tool_calls[0].function.arguments) == {"path": "a.py"}
    assert not _drop_messages(caplog)
    if mode == "shadow":
        snapshot = bridge.last_snapshot()
        assert snapshot is not None and snapshot.shadow_mismatch is False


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


def test_shadow_eviction_max_open_items_flags_mismatch() -> None:
    bridge = _bridge(strict=True, mode="shadow", max_open_items=1)
    bridge.on_sse_event("content", "First unclosed item.", item_id="m1")
    bridge.on_sse_event("content", "Second unclosed item.", item_id="m2")
    bridge.finalize()
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.shadow_mismatch is True


def test_env_flag_wires_from_env_into_bridge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("BRIDGE_TURN_LEDGER_MODE", raising=False)
    monkeypatch.setenv(STRICT_CROSS_ITEM_GUARD_ENV, "1")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing_dynamic_config.json"))
    cfg = BridgeTurnConfig.from_env()
    assert cfg.strict_cross_item_guard is True
    bridge = LiveToolStreamBridge.from_policy(
        emulate_tools=True,
        sse_writer=None,
        post_call_policy=PostCallPolicy(json_repair_enabled=True),
        config=cfg,
    )
    bridge.on_sse_event("content", _OPEN + _CALL + "}" + _CLOSE, item_id="m1")
    bridge.close_item("m1")
    result = bridge.finalize()
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].function.name == "read_file"
    assert json.loads(result.tool_calls[0].function.arguments) == {"path": "a.py"}
