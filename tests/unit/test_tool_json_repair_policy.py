"""L1: тесты ToolJsonRepairPolicy, приоритета dynamic_config > env > default и kill-switch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.tool_json_repair_policy import (
    CASE6_SIBLING_GUARD_KEY,
    DEFAULT_TOOL_JSON_REPAIR_POLICY,
    MAX_NESTING_DEPTH_KEY,
    MAX_ODD_CLOSE_CANDIDATES_KEY,
    MAX_QUOTE_CANDIDATES_KEY,
    MAX_TAIL_PROBE_CHARS_KEY,
    MAX_VERIFY_CHARS_KEY,
    TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY,
    VERIFY_BUDGET_MULTIPLIER_KEY,
    ToolJsonRepairPolicy,
    read_tool_json_repair_enabled_ssot,
    read_tool_json_repair_policy,
    read_tool_parse_error_http502_message_enabled,
)


def _write_cfg(path: Path, payload: object) -> None:
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def test_policy_defaults_without_config_or_env(tmp_path: Path) -> None:
    cfg = tmp_path / "missing.json"
    policy = read_tool_json_repair_policy(env={}, config_path=cfg)
    assert policy == DEFAULT_TOOL_JSON_REPAIR_POLICY
    assert policy == ToolJsonRepairPolicy(
        max_quote_candidates=512,
        max_verify_chars=65536,
        verify_budget_multiplier=4,
        max_nesting_depth=32,
        max_odd_close_candidates=16,
        max_tail_probe_chars=4096,
        case6_sibling_guard_enabled=True,
    )
    assert read_tool_parse_error_http502_message_enabled(env={}, config_path=cfg) is False
    assert read_tool_json_repair_enabled_ssot(env={}, config_path=cfg) is False


def test_policy_priority_dynamic_config_over_env_over_default(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    _write_cfg(
        cfg,
        {
            MAX_QUOTE_CANDIDATES_KEY: 1024,
            MAX_TAIL_PROBE_CHARS_KEY: "8192",
            CASE6_SIBLING_GUARD_KEY: False,
        },
    )
    env = {
        MAX_QUOTE_CANDIDATES_KEY: "256",
        MAX_VERIFY_CHARS_KEY: "131072",
        VERIFY_BUDGET_MULTIPLIER_KEY: "8",
        CASE6_SIBLING_GUARD_KEY: "true",
    }
    policy = read_tool_json_repair_policy(env=env, config_path=cfg)
    assert policy.max_quote_candidates == 1024
    assert policy.max_tail_probe_chars == 8192
    assert policy.case6_sibling_guard_enabled is False
    assert policy.max_verify_chars == 131072
    assert policy.verify_budget_multiplier == 8
    assert policy.max_nesting_depth == DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
    assert (
        policy.max_odd_close_candidates
        == DEFAULT_TOOL_JSON_REPAIR_POLICY.max_odd_close_candidates
    )


def test_policy_clamps_out_of_bounds_values(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    _write_cfg(
        cfg,
        {
            MAX_QUOTE_CANDIDATES_KEY: 999999,
            MAX_VERIFY_CHARS_KEY: 1,
            VERIFY_BUDGET_MULTIPLIER_KEY: 0,
            MAX_NESTING_DEPTH_KEY: 500,
            MAX_ODD_CLOSE_CANDIDATES_KEY: -5,
            MAX_TAIL_PROBE_CHARS_KEY: 999999,
        },
    )
    policy = read_tool_json_repair_policy(env={}, config_path=cfg)
    assert policy.max_quote_candidates == 4096
    assert policy.max_verify_chars == 4096
    assert policy.verify_budget_multiplier == 1
    assert policy.max_nesting_depth == 128
    assert policy.max_odd_close_candidates == 1
    assert policy.max_tail_probe_chars == 65536


def test_policy_rejects_bool_and_garbage_as_int_falls_back_safely(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    _write_cfg(
        cfg,
        {
            MAX_QUOTE_CANDIDATES_KEY: True,
            MAX_VERIFY_CHARS_KEY: False,
            VERIFY_BUDGET_MULTIPLIER_KEY: 3.5,
            MAX_NESTING_DEPTH_KEY: "not-a-number",
            MAX_ODD_CLOSE_CANDIDATES_KEY: None,
            CASE6_SIBLING_GUARD_KEY: "invalid-bool",
        },
    )
    env = {
        MAX_QUOTE_CANDIDATES_KEY: "300",
        MAX_VERIFY_CHARS_KEY: "bad",
    }
    policy = read_tool_json_repair_policy(env=env, config_path=cfg)
    assert policy.max_quote_candidates == 300
    assert policy.max_verify_chars == DEFAULT_TOOL_JSON_REPAIR_POLICY.max_verify_chars
    assert (
        policy.verify_budget_multiplier
        == DEFAULT_TOOL_JSON_REPAIR_POLICY.verify_budget_multiplier
    )
    assert policy.max_nesting_depth == DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
    assert (
        policy.max_odd_close_candidates
        == DEFAULT_TOOL_JSON_REPAIR_POLICY.max_odd_close_candidates
    )
    assert policy.case6_sibling_guard_enabled is True


def test_http502_kill_switch_restartless_and_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, raising=False)
    assert read_tool_parse_error_http502_message_enabled() is False

    _write_cfg(cfg, {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: True})
    assert read_tool_parse_error_http502_message_enabled() is True

    _write_cfg(cfg, {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: False})
    monkeypatch.setenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, "true")
    assert read_tool_parse_error_http502_message_enabled() is False

    _write_cfg(cfg, {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: True})
    monkeypatch.setenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, "false")
    assert read_tool_parse_error_http502_message_enabled() is True

    cfg.unlink()
    monkeypatch.setenv(TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY, "true")
    assert read_tool_parse_error_http502_message_enabled() is True


def test_http502_kill_switch_fail_closed_on_corrupt_symlink_or_invalid_value(
    tmp_path: Path,
) -> None:
    env = {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: "true"}

    bad_json = tmp_path / "bad.json"
    _ = bad_json.write_text("{broken", encoding="utf-8")
    assert read_tool_parse_error_http502_message_enabled(env=env, config_path=bad_json) is False

    non_dict = tmp_path / "list.json"
    _write_cfg(non_dict, [1, 2, 3])
    assert read_tool_parse_error_http502_message_enabled(env=env, config_path=non_dict) is False

    bad_val = tmp_path / "bad_val.json"
    _write_cfg(bad_val, {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: 123})
    assert read_tool_parse_error_http502_message_enabled(env=env, config_path=bad_val) is False

    target = tmp_path / "real.json"
    _write_cfg(target, {TOOL_PARSE_ERROR_HTTP502_MESSAGE_KEY: True})
    link = tmp_path / "symlink.json"
    link.symlink_to(target)
    assert read_tool_parse_error_http502_message_enabled(env=env, config_path=link) is False
