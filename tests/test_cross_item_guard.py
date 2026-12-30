"""Unit tests for cross_item_guard and Wave W1 tool_pass hooks."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from core.runtime_env import ConfigSnapshotError
from core.stdio_resident.cross_item_guard import (
    STRICT_CROSS_ITEM_GUARD_ENV,
    CrossItemGuardDecision,
    DropReason,
    emit_xml_tag_dropped,
    evaluate_cross_item_guard,
    log_cross_item_drop,
    read_strict_cross_item_guard_flag,
    sanitize_seed_token,
)
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer


def test_flag_priority_dynamic_config_overrides_env() -> None:
    assert read_strict_cross_item_guard_flag({}, dynamic_config_reader=lambda: None) is False
    assert read_strict_cross_item_guard_flag(
        {STRICT_CROSS_ITEM_GUARD_ENV: "true"}, dynamic_config_reader=lambda: None,
    ) is True
    assert read_strict_cross_item_guard_flag(
        {STRICT_CROSS_ITEM_GUARD_ENV: "true"},
        dynamic_config_reader=lambda: {STRICT_CROSS_ITEM_GUARD_ENV: False},
    ) is False
    assert read_strict_cross_item_guard_flag(
        {STRICT_CROSS_ITEM_GUARD_ENV: "false"},
        dynamic_config_reader=lambda: {STRICT_CROSS_ITEM_GUARD_ENV: True},
    ) is True


def test_flag_fail_closed_on_snapshot_error_and_file_config(tmp_path: Path) -> None:
    def _raise_snapshot_error() -> dict[str, object] | None:
        raise ConfigSnapshotError("corrupt")

    assert read_strict_cross_item_guard_flag(
        {STRICT_CROSS_ITEM_GUARD_ENV: "true"}, dynamic_config_reader=_raise_snapshot_error,
    ) is False

    cfg_path = tmp_path / "dynamic_config.json"
    cfg_path.write_text(f'{{"{STRICT_CROSS_ITEM_GUARD_ENV}": false}}', encoding="utf-8")
    assert read_strict_cross_item_guard_flag(
        {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg_path), STRICT_CROSS_ITEM_GUARD_ENV: "true"},
    ) is False

    bad_path = tmp_path / "bad_dynamic_config.json"
    bad_path.write_text("{not-json", encoding="utf-8")
    assert read_strict_cross_item_guard_flag(
        {"BRIDGE_DYNAMIC_CONFIG_PATH": str(bad_path), STRICT_CROSS_ITEM_GUARD_ENV: "true"},
    ) is False


@pytest.mark.parametrize(
    (
        "strict_guard",
        "saw_item_close",
        "multiple_items_seen",
        "saw_post_close_content",
        "saw_tc",
        "has_fallback_candidates",
        "saw_invoke_only",
        "expected",
    ),
    [
        # Legacy mode (strict_guard=False)
        (False, True, False, False, True, False, False, CrossItemGuardDecision(True, "legacy_close_block")),
        (False, False, True, False, True, False, False, CrossItemGuardDecision(True, "legacy_close_block")),
        (False, True, True, True, False, True, False, CrossItemGuardDecision(False, None)),
        (False, False, False, True, True, True, False, CrossItemGuardDecision(False, None)),
        # Strict mode: single closed item without post-close continuation is repairable
        (True, True, False, False, True, False, False, CrossItemGuardDecision(False, None)),
        (True, True, False, False, True, True, False, CrossItemGuardDecision(False, None)),
        (True, False, False, False, True, True, False, CrossItemGuardDecision(False, None)),
        # Strict mode: cross-item multiple items
        (True, True, True, False, True, False, False, CrossItemGuardDecision(True, "cross_item_glue")),
        (True, False, True, False, False, False, False, CrossItemGuardDecision(False, None)),
        # Strict mode: post-close continuation
        (True, True, False, True, True, False, False, CrossItemGuardDecision(True, "cross_item_glue")),
        (True, True, False, True, False, True, False, CrossItemGuardDecision(True, "cross_item_glue")),
        (True, True, False, True, False, False, False, CrossItemGuardDecision(False, None)),
        # Strict mode: split-tag candidate with saw_tc=False across items
        (True, False, True, False, False, True, False, CrossItemGuardDecision(True, "cross_item_glue")),
        # Strict mode: invoke-only turns are preserved unless saw_tc=True
        (True, True, True, True, False, True, True, CrossItemGuardDecision(False, None)),
        (True, False, True, False, False, True, True, CrossItemGuardDecision(False, None)),
        (True, False, True, False, True, True, True, CrossItemGuardDecision(True, "cross_item_glue")),
    ],
)
def test_evaluate_cross_item_guard_matrix(
    strict_guard: bool,
    saw_item_close: bool,
    multiple_items_seen: bool,
    saw_post_close_content: bool,
    saw_tc: bool,
    has_fallback_candidates: bool,
    saw_invoke_only: bool,
    expected: CrossItemGuardDecision,
) -> None:
    decision = evaluate_cross_item_guard(
        strict_guard=strict_guard,
        saw_item_close=saw_item_close,
        multiple_items_seen=multiple_items_seen,
        saw_post_close_content=saw_post_close_content,
        saw_tc=saw_tc,
        has_fallback_candidates=has_fallback_candidates,
        saw_invoke_only=saw_invoke_only,
    )
    assert decision == expected


@pytest.mark.parametrize(
    "reason",
    ["legacy_close_block", "cross_item_glue", "single_item_repair_disagreement"],
)
def test_emit_xml_tag_dropped_structured_without_xml_or_secrets(
    caplog: pytest.LogCaptureFixture,
    reason: DropReason,
) -> None:
    logger = logging.getLogger("test.cross_item_guard")
    with caplog.at_level(logging.INFO, logger=logger.name):
        emit_xml_tag_dropped(
            logger, drop_reason=reason, strict_guard=True, multiple_items_seen=True,
            saw_post_close_content=False, turn_seed="seed-7", candidate_count=2,
        )
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert msg == (
        f"xml_tag_dropped drop_reason={reason} strict_guard=True "
        "multiple_items=True post_close=False seed=seed-7 candidates=2"
    )
    assert "\n" not in msg and "<tool_call>" not in msg and "<arguments>" not in msg


@pytest.mark.parametrize(
    ("raw_seed", "expected_seed"),
    [
        ("<tool_call>\nsecret arg", "tool_cal"),
        ("   ", "unknown"),
        ("abcdef123456789", "abcdef12"),
    ],
)
def test_emit_xml_tag_dropped_sanitizes_turn_seed(
    caplog: pytest.LogCaptureFixture,
    raw_seed: str,
    expected_seed: str,
) -> None:
    assert sanitize_seed_token(raw_seed) == expected_seed
    logger = logging.getLogger("test.cross_item_guard.seed")
    with caplog.at_level(logging.INFO, logger=logger.name):
        emit_xml_tag_dropped(
            logger, drop_reason="cross_item_glue", strict_guard=True, multiple_items_seen=True,
            saw_post_close_content=False, turn_seed=raw_seed, candidate_count=1,
        )
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,8}", expected_seed)
    assert f"seed={expected_seed} candidates=1" in msg
    assert "\n" not in msg and "<tool_call>" not in msg and "secret" not in msg


def test_log_cross_item_drop_skips_zero_candidates(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("test.cross_item_guard.zero")
    decision = CrossItemGuardDecision(True, "cross_item_glue")
    with caplog.at_level(logging.INFO, logger=logger.name):
        emitted = log_cross_item_drop(
            logger, decision, emit=True, already_emitted=False, strict_guard=True,
            multiple_items_seen=True, saw_post_close_content=False, turn_seed="seed-1", candidate_count=0,
        )
    assert emitted is False and not caplog.records


def test_bridge_turn_config_from_env_strict_cross_item_guard(tmp_path: Path) -> None:
    missing_cfg = str(tmp_path / "missing_dynamic_config.json")
    default_cfg = BridgeTurnConfig.from_env({"BRIDGE_DYNAMIC_CONFIG_PATH": missing_cfg})
    assert default_cfg.strict_cross_item_guard is False
    assert BridgeTurnConfig().strict_cross_item_guard is False

    enabled_cfg = BridgeTurnConfig.from_env(
        {"BRIDGE_DYNAMIC_CONFIG_PATH": missing_cfg, STRICT_CROSS_ITEM_GUARD_ENV: "1"},
    )
    assert enabled_cfg.strict_cross_item_guard is True


def test_item_xml_framer_close_item_reports_unclosed_call() -> None:
    framer = ItemXmlFramer()
    assert framer.close_item("missing") is False

    framer.feed("plain", "hello without tags")
    assert framer.close_item("plain") is False

    framer.feed("unclosed", "<tool_call><name>read</name><arguments>{")
    assert framer.close_item("unclosed") is True
    assert framer.close_item("unclosed") is False

    closed_calls = framer.feed(
        "closed",
        '<tool_call><name>read</name><arguments>{"p": 1}</arguments></tool_call>',
    )
    assert len(closed_calls) == 1
    assert framer.close_item("closed") is False

    framer.feed(
        "mixed",
        '<tool_call><name>a</name><arguments>{}</arguments></tool_call><tool_call><name>b',
    )
    assert framer.close_item("mixed") is True
