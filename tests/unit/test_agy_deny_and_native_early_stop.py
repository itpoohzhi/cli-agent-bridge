"""L1 unit tests for emulate deny-all isolation and AGY native tool early stop."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.stdio_drivers import agy_pool_session  # noqa: E402
from core.agy_native_early_stop import (  # noqa: E402
    AGY_NATIVE_TOOL_EARLY_STOP_FLAG,
    NATIVE_TOOL_EARLY_STOP_ERR,
    ctx_has_attachments,
    load_native_tool_early_stop_enabled,
    should_early_stop_native_tool,
)
from core.launch_isolation_boundary import EMULATE_ISOLATION_SETTINGS_JSON  # noqa: E402
from core.stdio_resident.protocol_driver import DecodedChunk  # noqa: E402
from core.system_reason_codes import SYSTEM_REASON_CODES  # noqa: E402

_EXPECTED_REASON_CODES = (
    "resident_admission_release_failed",
    "resident_standby_release_failed",
    "agy_slot_factory_release_claimed_failed",
    "resident_live_parser_error",
    "native_tool_early_stop",
)


def test_emulate_isolation_settings_json_denies_all_native_tools() -> None:
    parsed = json.loads(EMULATE_ISOLATION_SETTINGS_JSON)
    assert parsed["allowNonWorkspaceAccess"] is False
    assert parsed["trustedWorkspaces"] == []
    assert parsed["permissions"] == {"allow": [], "deny": ["*"]}
    assert parsed["toolPermission"] == "request-review"


def test_system_reason_codes_contains_expected_entries() -> None:
    for code in _EXPECTED_REASON_CODES:
        assert code in SYSTEM_REASON_CODES


def test_native_early_stop_constants_and_default_env(tmp_path: Path) -> None:
    assert AGY_NATIVE_TOOL_EARLY_STOP_FLAG == "AGY_NATIVE_TOOL_EARLY_STOP_ENABLED"
    assert NATIVE_TOOL_EARLY_STOP_ERR == "native_tool_early_stop"
    missing = tmp_path / "dynamic_config.json"
    assert load_native_tool_early_stop_enabled(env={}, default_path=missing) is False
    assert load_native_tool_early_stop_enabled(
        env={AGY_NATIVE_TOOL_EARLY_STOP_FLAG: "true"}, default_path=missing
    ) is True


def test_load_native_early_stop_config_overrides_env(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(json.dumps({AGY_NATIVE_TOOL_EARLY_STOP_FLAG: False}), encoding="utf-8")
    assert load_native_tool_early_stop_enabled(
        env={AGY_NATIVE_TOOL_EARLY_STOP_FLAG: "true"}, default_path=cfg
    ) is False
    cfg.write_text(json.dumps({AGY_NATIVE_TOOL_EARLY_STOP_FLAG: True}), encoding="utf-8")
    assert load_native_tool_early_stop_enabled(
        env={AGY_NATIVE_TOOL_EARLY_STOP_FLAG: "false"}, default_path=cfg
    ) is True


def test_load_native_early_stop_fail_closed_on_bad_config(tmp_path: Path) -> None:
    env_on = {AGY_NATIVE_TOOL_EARLY_STOP_FLAG: "true"}
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    assert load_native_tool_early_stop_enabled(env=env_on, default_path=corrupt) is False
    non_dict = tmp_path / "list.json"
    non_dict.write_text(json.dumps([True]), encoding="utf-8")
    assert load_native_tool_early_stop_enabled(env=env_on, default_path=non_dict) is False
    target = tmp_path / "real.json"
    target.write_text(json.dumps({AGY_NATIVE_TOOL_EARLY_STOP_FLAG: True}), encoding="utf-8")
    link = tmp_path / "dynamic_config.json"
    link.symlink_to(target)
    assert load_native_tool_early_stop_enabled(env=env_on, default_path=link) is False


@pytest.mark.parametrize(
    ("enabled", "emulate_tools", "has_attachments", "zero_canon", "tool_calls", "expected"),
    [
        (True, True, False, False, [{"name": "write_file"}], True),
        (False, True, False, False, [{"name": "write_file"}], False),
        (True, False, False, False, [{"name": "write_file"}], False),
        (True, True, True, False, [{"name": "write_file"}], False),
        (True, True, False, True, [{"name": "write_file"}], False),
        (True, True, False, False, [], False),
        (True, True, False, False, None, False),
    ],
)
def test_should_early_stop_native_tool_matrix(
    enabled: bool,
    emulate_tools: bool,
    has_attachments: bool,
    zero_canon: bool,
    tool_calls: list[dict[str, Any]] | None,
    expected: bool,
) -> None:
    assert should_early_stop_native_tool(
        enabled=enabled,
        emulate_tools=emulate_tools,
        has_attachments=has_attachments,
        zero_canon=zero_canon,
        tool_calls=tool_calls,
    ) is expected


@pytest.mark.parametrize(
    ("ctx_kwargs", "expected"),
    [
        ({}, False),
        ({"has_attachments": False}, False),
        ({"has_attachments": True}, True),
        ({"images": []}, False),
        ({"images": ["img.png"]}, True),
        ({"attachments": []}, False),
        ({"attachments": [{"name": "a.txt"}]}, True),
        ({"documents": []}, False),
        ({"documents": ["doc.pdf"]}, True),
    ],
)
def test_ctx_has_attachments(ctx_kwargs: dict[str, Any], expected: bool) -> None:
    assert ctx_has_attachments(SimpleNamespace(**ctx_kwargs)) is expected


def _make_chunk(
    tool_calls: list[dict[str, str]] | None = None, *, is_terminal: bool = False
) -> DecodedChunk:
    return DecodedChunk(
        text="", reasoning="", tool_calls=list(tool_calls or []),
        is_terminal=is_terminal, is_tool_stop=False, raw={}, error=None,
    )


def _make_ctx(**overrides: bool) -> Any:
    data: dict[str, Any] = {
        "emulate_tools": True, "zero_canon": False, "has_attachments": False,
        "images": [], "attachments": [], "documents": [],
        "request_id": "req-early-stop-test", "model": "gemini-4-neon",
        "log_fn": lambda _msg: None,
        "tool_schemas": (), "rid": "req-early-stop-test",
        "turn_id": "turn-1", "cancelled": False,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class _FakeDriver:
    def __init__(self, chunks: list[Any], terminal_indices: set[int]) -> None:
        self._chunks = chunks
        self._terminal_indices = terminal_indices
        self.calls = 0

    def decode_line(self, line: str) -> Any:
        del line
        idx = self.calls
        self.calls += 1
        return self._chunks[idx] if idx < len(self._chunks) else _make_chunk()

    def is_terminal(self, line: str, chunk: Any) -> bool:
        del line, chunk
        return (self.calls - 1) in self._terminal_indices


def test_pool_turn_stream_early_stop_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(AGY_NATIVE_TOOL_EARLY_STOP_FLAG, "false")
    driver = _FakeDriver([_make_chunk([{"name": "write_file"}]), _make_chunk()], {1})
    stream = agy_pool_session.PoolTurnStream(_make_ctx(), None, threading.Lock(), lambda: True)
    assert stream._consume_line(driver, '{"type":"tool_call"}\n') is True
    assert stream._acc.err != NATIVE_TOOL_EARLY_STOP_ERR
    assert stream._consume_line(driver, '{"type":"result"}\n') is False
    assert stream._acc.err != NATIVE_TOOL_EARLY_STOP_ERR


def test_pool_turn_stream_early_stop_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(AGY_NATIVE_TOOL_EARLY_STOP_FLAG, "true")
    driver = _FakeDriver([_make_chunk([{"name": "write_file"}]), _make_chunk()], {1})
    stream = agy_pool_session.PoolTurnStream(_make_ctx(), None, threading.Lock(), lambda: True)
    assert stream._consume_line(driver, '{"type":"tool_call"}\n') is False
    assert stream._acc.err == NATIVE_TOOL_EARLY_STOP_ERR
    assert driver.calls == 1


@pytest.mark.parametrize(
    "ctx_overrides",
    [{"zero_canon": True}, {"has_attachments": True}, {"emulate_tools": False}],
)
def test_pool_turn_stream_early_stop_bypassed_by_ctx(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ctx_overrides: dict[str, bool]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(AGY_NATIVE_TOOL_EARLY_STOP_FLAG, "true")
    driver = _FakeDriver([_make_chunk([{"name": "write_file"}]), _make_chunk()], {1})
    stream = agy_pool_session.PoolTurnStream(_make_ctx(**ctx_overrides), None, threading.Lock(), lambda: True)
    assert stream._consume_line(driver, '{"type":"tool_call"}\n') is True
    assert stream._acc.err != NATIVE_TOOL_EARLY_STOP_ERR
    assert stream._consume_line(driver, '{"type":"result"}\n') is False
    assert stream._acc.err != NATIVE_TOOL_EARLY_STOP_ERR
