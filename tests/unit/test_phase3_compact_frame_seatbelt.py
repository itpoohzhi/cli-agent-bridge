"""Deterministic regression coverage for the four Phase 3 waves."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

import json
import logging
import os
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_frame_policy import (
    measure_user_frame,
    resolve_effective_threshold,
)
from adapters.stdio_drivers.agy_launch_contract import build_agy_argv_spec
from adapters.stdio_drivers.agy_resident_turn_io import encode_measured_frame
from core import agy_extended_frame_policy as frames
from core import agy_prompt_tool_compactor as compactor
from core import seatbelt_cwd_guard as guard
from core.agy_resident_home import PoolPolicy
from core.log_redaction import mask_long_tokens
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.stdio_resident.frame_admission import admit_resident_frame
from core.tool_schema_balanced import verify_structural_equivalence

BASE = HARD_FRAME_CLAMP_BYTES
EXTENDED = frames.AGY_EXTENDED_FRAME_CLAMP_BYTES
FLAG = frames.AGY_EXTENDED_FRAME_CLAMP_FLAG
ARGV = ("agy", "--print")


def _tools() -> list[dict[str, Any]]:
    description = "Read the requested document and return its textual contents. " * 100
    parameter = {"type": "string", "description": "Path to the input document. " * 100}
    function = {
        "name": "read_document",
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {"path": parameter},
            "required": ["path"],
        },
    }
    return [{"type": "function", "function": function}]


def _prompt_for_frame_size(target_bytes: int) -> str:
    overhead = measure_user_frame("", None, set()).encoded_frame_bytes
    prompt = "x" * (target_bytes - overhead)
    measured = measure_user_frame(
        prompt, None, set(), threshold_bytes=EXTENDED, max_ceiling=EXTENDED
    )
    assert measured.encoded_frame_bytes == target_bytes
    return prompt


@pytest.mark.parametrize(
    ("mode", "emulate", "backend"),
    [("off", True, "agy"), ("balanced", False, "agy"), ("balanced", True, "codex")],
)
def test_compaction_bypass(mode: str, emulate: bool, backend: str) -> None:
    tools = _tools()
    original = deepcopy(tools)
    result = compactor.maybe_compact_tools_for_prompt(
        tools, emulate_tools=emulate, backend=backend, mode=mode
    )
    assert result is tools
    assert tools == original


def test_balanced_compaction(caplog: pytest.LogCaptureFixture) -> None:
    tools = _tools()
    original = deepcopy(tools)
    with caplog.at_level(logging.INFO, logger=compactor.__name__):
        result = compactor.maybe_compact_tools_for_prompt(
            tools, emulate_tools=True, backend="agy", mode="balanced"
        )
    assert tools == original
    assert len(json.dumps(result)) < len(json.dumps(original))
    assert verify_structural_equivalence(original, result) is True
    before, after = original[0]["function"], result[0]["function"]
    assert after["name"] == before["name"]
    assert len(after.get("description", "")) < len(before["description"])
    old, new = before["parameters"], after["parameters"]
    assert new["required"] == old["required"]
    assert new["properties"].keys() == old["properties"].keys()
    path = new["properties"]["path"]
    assert len(path.get("description", "")) < len(old["properties"]["path"]["description"])
    assert any(
        r.levelno == logging.INFO and "compact_tools_applied" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("policy_failure", [False, True])
def test_compaction_fails_safe(
    monkeypatch: pytest.MonkeyPatch, policy_failure: bool
) -> None:
    tools = _tools()
    original = deepcopy(tools)
    if policy_failure:
        hook = Mock(side_effect=RuntimeError("policy unavailable"))
        monkeypatch.setattr(compactor, "load_resident_accel_policy", hook)
    else:
        hook = Mock(return_value=False)
        monkeypatch.setattr(compactor, "verify_structural_equivalence", hook)
    result = compactor.maybe_compact_tools_for_prompt(
        tools, emulate_tools=True, backend="agy", mode=None if policy_failure else "balanced"
    )
    hook.assert_called_once()
    assert result is tools
    assert tools == original


def test_compaction_empty_backend_and_compact_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _tools()
    original = deepcopy(tools)
    empty = compactor.maybe_compact_tools_for_prompt(
        tools, emulate_tools=True, backend="", mode="balanced"
    )
    assert empty is tools and tools == original
    hook = Mock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(compactor, "compact_tool_schemas", hook)
    failed = compactor.maybe_compact_tools_for_prompt(
        tools, emulate_tools=True, backend="agy", mode="balanced"
    )
    hook.assert_called_once()
    assert failed is tools and tools == original


def test_frame_ceiling_defaults() -> None:
    assert BASE == 98_304
    assert EXTENDED == 184_320
    assert frames.effective_agy_frame_ceiling(extended_enabled=False) == BASE
    assert frames.effective_agy_frame_ceiling(extended_enabled=True) == EXTENDED
    assert frames.resolve_extended_frame_clamp_enabled(None, {}) is False


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False)])
def test_extended_flag_sources(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool
) -> None:
    resolve = frames.resolve_extended_frame_clamp_enabled
    assert resolve({FLAG: raw}, {}) is expected
    monkeypatch.setenv(FLAG, raw)
    assert resolve(None, os.environ) is expected


def test_extended_config_fails_closed(tmp_path: Path) -> None:
    load = frames.load_extended_frame_clamp_enabled
    config = tmp_path / "config.json"
    assert load(config, env={}) is False
    _ = config.write_text("{invalid", encoding="utf-8")
    assert load(config, env={}) is False
    _ = config.write_text(json.dumps({FLAG: True}), encoding="utf-8")
    assert load(config, env={}) is True
    link = tmp_path / "linked.json"
    link.symlink_to(config)
    assert load(link, env={}) is False


def test_extended_config_env_fallback_only_when_absent(tmp_path: Path) -> None:
    load = frames.load_extended_frame_clamp_enabled
    env = {FLAG: "true"}
    assert load(tmp_path / "missing.json", env=env) is True
    corrupt = tmp_path / "corrupt.json"
    _ = corrupt.write_text("{bad", encoding="utf-8")
    assert load(corrupt, env=env) is False
    target = tmp_path / "target.json"
    _ = target.write_text(json.dumps({FLAG: True}), encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert load(link, env=env) is False


def test_resident_default_rejects_oversize() -> None:
    result = admit_resident_frame(b"x" * (BASE + 1))
    assert not result.accepted
    assert result.threshold_bytes == BASE
    assert result.frame_bytes == b""
    assert result.fallback_category == "frame_oversize"


@pytest.mark.parametrize(
    ("size", "ceiling", "accepted"),
    [(EXTENDED, EXTENDED, True), (EXTENDED + 1, EXTENDED, False),
     (EXTENDED + 1, 999_999, False)],
)
def test_resident_extended_boundary(size: int, ceiling: int, accepted: bool) -> None:
    data = b"x" * size
    result = admit_resident_frame(data, threshold_bytes=ceiling, max_ceiling=ceiling)
    assert result.accepted is accepted
    assert result.threshold_bytes == EXTENDED
    assert result.frame_bytes == (data if accepted else b"")


def test_user_frame_requires_extended_ceiling() -> None:
    prompt = "x" * 120_000
    default = measure_user_frame(prompt, None, set(), threshold_bytes=EXTENDED)
    assert default.threshold_bytes == BASE
    assert not default.accepted
    assert default.frame_bytes is None
    raised = measure_user_frame(
        prompt, None, set(), threshold_bytes=EXTENDED, max_ceiling=EXTENDED
    )
    assert BASE < raised.encoded_frame_bytes <= EXTENDED
    assert raised.encoded_frame_bytes == default.encoded_frame_bytes
    assert raised.threshold_bytes == EXTENDED
    assert raised.accepted and raised.frame_bytes is not None


def test_effective_threshold_requires_opt_in() -> None:
    assert resolve_effective_threshold(150_000) == (BASE, False, "invalid_frame_policy")
    assert resolve_effective_threshold(150_000, max_ceiling=EXTENDED) == (150_000, True, None)


def test_explicit_frame_clamp_not_widened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG, "true")
    driver = AgyStreamJsonDriver()
    explicit = encode_measured_frame(
        _prompt_for_frame_size(150_001), driver, PoolPolicy(frame_clamp_bytes=150_000), set()
    )
    assert explicit == (b"", 150_001, "frame_oversize")
    frame, size, reason = encode_measured_frame(
        _prompt_for_frame_size(120_000), driver, PoolPolicy(frame_clamp_bytes=BASE), set()
    )
    assert frame != b"" and size == 120_000 and reason == "ok"
    assert resolve_effective_threshold(150_000, base_limit=BASE, max_ceiling=EXTENDED) == (
        BASE, True, None
    )


def test_seatbelt_profile(tmp_path: Path) -> None:
    expected = (
        '(version 1)\n(allow default)\n'
        f'(deny file-write* (subpath "{tmp_path.resolve()}"))\n'
    )
    assert guard.build_deny_cwd_write_profile(tmp_path) == expected


@pytest.mark.parametrize("cwd", ["relative", "/", '/bad"dir', "/bad\\dir", "/bad\ndir", ""])
def test_invalid_seatbelt_cwd(cwd: str) -> None:
    with pytest.raises(ValueError, match="^invalid_seatbelt_cwd$"):
        guard.build_deny_cwd_write_profile(cwd)


def test_seatbelt_wrap_errors(tmp_path: Path) -> None:
    wrap = guard.wrap_argv_with_seatbelt
    with pytest.raises(ValueError, match="^empty_argv$"):
        wrap((), tmp_path)
    with pytest.raises(RuntimeError, match="^seatbelt_unavailable$"):
        wrap(ARGV, tmp_path, platform="linux")
    with pytest.raises(RuntimeError, match="^seatbelt_unavailable$"):
        wrap(ARGV, tmp_path, platform="darwin", sandbox_bin=str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="^seatbelt_cwd_required$"):
        guard.maybe_wrap_seatbelt_argv(ARGV, cwd=None, enabled=True, emulate_tools=True)


def test_seatbelt_conflict_and_invalid_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(guard, "is_seatbelt_supported", Mock(return_value=True))
    sandbox = "/usr/bin/sandbox-exec"
    conflict = [sandbox, "-p", "(version 1)(allow default)", "/bin/true"]
    with pytest.raises(ValueError, match="^conflicting_seatbelt_argv$"):
        guard.wrap_argv_with_seatbelt(conflict, tmp_path, platform="darwin", sandbox_bin=sandbox)
    exact = (sandbox, "-p", guard.build_deny_cwd_write_profile(tmp_path), "/bin/true")
    assert (
        guard.wrap_argv_with_seatbelt(exact, tmp_path, platform="darwin", sandbox_bin=sandbox)
        == exact
    )
    with pytest.raises(ValueError, match="^invalid_argv_command$"):
        guard.wrap_argv_with_seatbelt(["-flag"], tmp_path, platform="darwin", sandbox_bin=sandbox)
    with pytest.raises(ValueError):
        guard.maybe_wrap_seatbelt_argv(
            conflict, cwd=tmp_path, enabled=True, emulate_tools=True, platform="darwin"
        )


@pytest.mark.parametrize(
    ("enabled", "emulate", "attachments", "zero"),
    [(False, True, False, False), (True, False, False, False),
     (True, True, True, False), (True, True, False, True)],
)
def test_seatbelt_bypass(
    enabled: bool, emulate: bool, attachments: bool, zero: bool
) -> None:
    result = guard.maybe_wrap_seatbelt_argv(
        ARGV, cwd=None, enabled=enabled, emulate_tools=emulate,
        has_attachments=attachments, zero_canon=zero, platform="linux",
    )
    assert result == (ARGV, False)


def test_seatbelt_launch_and_idempotence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(guard, "is_seatbelt_supported", Mock(return_value=True))
    base = (
        "agy", "--input-format", "stream-json", "--output-format", "stream-json",
        "--print-timeout", "30",
    )
    options: dict[str, object] = {"emulate_tools": True, "cwd": tmp_path}
    plain = build_agy_argv_spec(base, options, print_timeout="30")
    assert plain.argv == base
    assert plain.isolation_mode == "off"
    options["seatbelt_deny_cwd_write_enabled"] = True
    spec = build_agy_argv_spec(base, options, print_timeout="30")
    profile = guard.build_deny_cwd_write_profile(tmp_path)
    assert spec.argv == ("/usr/bin/sandbox-exec", "-p", profile, *base)
    assert spec.isolation_mode == "seatbelt_ro_cwd"
    assert guard.wrap_argv_with_seatbelt(spec.argv, tmp_path, platform="darwin") == spec.argv


def test_repair_telemetry_field_is_not_masked() -> None:
    message = "agy_live_repair_state req_id=r1 effective_json_repair_enabled=True"
    assert "effective_json_repair_enabled=True" in mask_long_tokens(message)
