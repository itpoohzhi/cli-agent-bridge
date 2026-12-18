"""P3-W4: чистые unit-тесты политики и хуков срыва на нативные инструменты agy CLI."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from core.agy_native_tools_slip_policy import (
    FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD as FLAG,
    SLIP_ERROR_MESSAGE,
    SlipInput,
    SlipReason,
    evaluate_native_tools_slip,
    has_auto_denied_permission_marker,
    is_native_tools_slip_guard_enabled,
    reinforce_emulate_prompt,
)

MARKER = "[DSH_NATIVE_TOOLS_PROHIBITION]"
ATTACH_RULE = "Native view_file is allowed ONLY for files listed in [attachments]."
DENIED = 'Jetski: no output produced. required the "command" permission, so it was auto-denied'
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def rt(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO / "bridges" / "agy-bridge"))
    return importlib.import_module("agy_runtime.native_tools_slip_runtime")


def _cfg(tmp_path: Path, value: object = None) -> Path:
    """Конфиг с флагом; value=None -> валидный JSON без ключа флага."""
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text(json.dumps({} if value is None else {FLAG: value}), encoding="utf-8")
    return path


def _inp(**kw: object) -> SlipInput:
    base: dict[str, object] = {
        "emulate_tools": True, "has_attachments": False, "zero_canon": False,
        "state": "done", "rc": 0, "text": "", "tool_calls_count": 0, "tool_events": 0,
        "err": DENIED, "stderr_tail": "", "stream_committed": False,
    }
    return SlipInput(**{**base, **kw})  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("value", [True, False])
def test_guard_flag_from_config_with_empty_env(tmp_path: Path, value: bool) -> None:
    assert is_native_tools_slip_guard_enabled(_cfg(tmp_path, value), env={}) is value


def test_guard_flag_config_has_priority_over_env(tmp_path: Path) -> None:
    env = {FLAG: "true"}
    assert is_native_tools_slip_guard_enabled(_cfg(tmp_path, False), env=env) is False
    assert is_native_tools_slip_guard_enabled(_cfg(tmp_path), env=env) is True
    assert is_native_tools_slip_guard_enabled(tmp_path / "missing.json", env=env) is False


def test_guard_flag_env_none_reads_process_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv(FLAG, "true")
    assert is_native_tools_slip_guard_enabled(cfg) is True
    assert is_native_tools_slip_guard_enabled(cfg, env={}) is False
    monkeypatch.setenv(FLAG, "false")
    assert is_native_tools_slip_guard_enabled(cfg) is False


@pytest.mark.parametrize(("text", "expected"), [
    ('tool required the "read_file" permission', True),
    ("so it was auto-denied", True),
    ("ordinary upstream error", False),
])
def test_auto_denied_marker(text: str, expected: bool) -> None:
    assert has_auto_denied_permission_marker(text) is expected


@pytest.mark.parametrize("kw", [
    {"text": "", "tool_calls_count": 1},
    {"text": "ответ", "tool_calls_count": 0},
    {"state": "client_gone"},
    {"emulate_tools": False},
    {"zero_canon": True},
])
def test_evaluate_clean_cases(kw: dict[str, object]) -> None:
    verdict = evaluate_native_tools_slip(_inp(**kw), enabled=True)
    assert verdict.slipped is False
    assert verdict.reason is SlipReason.NONE


def test_evaluate_denied_retry_then_fail_closed() -> None:
    first = evaluate_native_tools_slip(_inp(), enabled=True)
    assert (first.slipped, first.reason, first.action) == (
        True, SlipReason.AUTO_DENIED_PERMISSION, "retry_fresh_cid")
    last = evaluate_native_tools_slip(_inp(retry_attempt=1), enabled=True)
    assert (last.action, last.error_message) == ("fail_closed_error", SLIP_ERROR_MESSAGE)


def test_evaluate_tool_events_need_no_attachments() -> None:
    kw: dict[str, object] = {"err": "", "tool_events": 2}
    assert evaluate_native_tools_slip(_inp(**kw), enabled=True).slipped is True
    assert evaluate_native_tools_slip(_inp(has_attachments=True, **kw), enabled=True).slipped is False


@pytest.mark.parametrize("kw", [
    {"enabled": False}, {"emulate_tools": False}, {"zero_canon": True}])
def test_reinforce_noop_per_condition(kw: dict[str, bool]) -> None:
    args = {"enabled": True, "emulate_tools": True, "zero_canon": False} | kw
    assert reinforce_emulate_prompt("p", has_attachments=False, **args) == "p"


def test_reinforce_is_idempotent() -> None:
    args = {"emulate_tools": True, "has_attachments": True, "zero_canon": False, "enabled": True}
    once = reinforce_emulate_prompt("p", **args)
    assert once.count(MARKER) == 1 and ATTACH_RULE in once
    assert reinforce_emulate_prompt(once, **args) == once


def test_runtime_reinforce_skips_when_not_applicable(rt: ModuleType, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, True)
    for ctx in ({"emulate_tools": False, "prompt": "p"},
                {"emulate_tools": True, "zero_canon": True, "prompt": "p"}):
        assert rt.maybe_reinforce_ctx_prompts(ctx, cfg) is False
        assert ctx["prompt"] == "p"
    off: dict[str, object] = {"emulate_tools": True, "prompt": "p"}
    assert rt.maybe_reinforce_ctx_prompts(off, _cfg(tmp_path, False)) is False
    assert off["prompt"] == "p"


@pytest.mark.parametrize("extra", [
    {"add_dir": "/tmp/a"}, {"images": ["x"]}, {"img_dir": "/tmp/i"}, {"has_attachments": True},
])
def test_runtime_reinforce_detects_attachments(
    rt: ModuleType, tmp_path: Path, extra: dict[str, object],
) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "p", **extra}
    assert rt.maybe_reinforce_ctx_prompts(ctx, _cfg(tmp_path, True)) is True
    assert ATTACH_RULE in str(ctx["prompt"])


def test_runtime_reinforce_empty_prompt_and_no_attachments(rt: ModuleType, tmp_path: Path) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": ""}
    assert rt.maybe_reinforce_ctx_prompts(ctx, _cfg(tmp_path, True)) is True
    assert MARKER in str(ctx["prompt"]) and "also prohibited" in str(ctx["prompt"])
    assert "full_prompt" not in ctx


def test_runtime_handle_slip_retries_with_fresh_cid(rt: ModuleType, tmp_path: Path) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "p", "conversation_id": "old"}
    out: dict[str, object] = {"state": "done", "rc": 0, "text": None, "err": None, "tool_events": 2}
    calls: list[str] = []
    handled = rt.maybe_handle_native_tools_slip(
        ctx, SimpleNamespace(), out, config_path=_cfg(tmp_path, True),
        invalidate_cid_fn=lambda: calls.append("inv"), log_fn=calls.append,
    )
    assert handled is True and calls[0].startswith("native_tools_slip_detected") and calls[-1] == "inv"
    assert str(ctx["prompt"]).startswith("[DSH_SLIP_RECOVERY reason=native_tool_events_empty_output]")
    assert (ctx["conversation_id"], ctx["hot_resumed"], ctx["_native_tools_slip_retries"]) == ("", False, 1)


def test_runtime_handle_slip_fail_closed_after_retry(rt: ModuleType, tmp_path: Path) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "p", "_native_tools_slip_retries": 1}
    out: dict[str, object] = {"state": "done", "rc": 0, "text": "", "err": DENIED}
    handled = rt.maybe_handle_native_tools_slip(
        ctx, SimpleNamespace(), out, config_path=_cfg(tmp_path, True),
        invalidate_cid_fn=lambda: None, log_fn=lambda _m: None,
    )
    assert handled is False and (out["state"], out["rc"]) == ("agy_error", 1)
    assert out["err"] == SLIP_ERROR_MESSAGE


def test_runtime_health_fields(rt: ModuleType, tmp_path: Path) -> None:
    for value in (True, False):
        got = rt.slip_guard_health_fields(_cfg(tmp_path, value))
        assert got == {"native_tools_slip_guard_enabled": value}


def test_runtime_reinforce_both_prompt_keys_and_none_prompt(rt: ModuleType, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, True)
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "p", "full_prompt": "fp"}
    assert rt.maybe_reinforce_ctx_prompts(ctx, cfg) is True
    assert MARKER in str(ctx["prompt"]) and MARKER in str(ctx["full_prompt"])
    assert "fp" in str(ctx["full_prompt"])
    none_ctx: dict[str, object] = {"emulate_tools": True, "prompt": None}
    assert rt.maybe_reinforce_ctx_prompts(none_ctx, cfg) is True
    assert MARKER in str(none_ctx["prompt"])


def test_runtime_reinforce_keeps_original_prompt_text(rt: ModuleType, tmp_path: Path) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "сохранить-исходник"}
    assert rt.maybe_reinforce_ctx_prompts(ctx, _cfg(tmp_path, True)) is True
    assert "сохранить-исходник" in str(ctx["prompt"])


@pytest.mark.parametrize(("out", "expected_state"), [
    ({"state": "client_gone", "rc": 0, "text": "", "tool_events": 2}, "client_gone"),
    ({"state": "done", "rc": 0, "text": "готовый ответ", "tool_events": 2}, "done"),
])
def test_runtime_handle_slip_clean_cases_are_noop(
    rt: ModuleType, tmp_path: Path, out: dict[str, object], expected_state: str,
) -> None:
    calls: list[str] = []
    handled = rt.maybe_handle_native_tools_slip(
        {"emulate_tools": True, "prompt": "p"}, SimpleNamespace(), out,
        config_path=_cfg(tmp_path, True),
        invalidate_cid_fn=lambda: calls.append("inv"), log_fn=lambda _m: None,
    )
    assert handled is False and out["state"] == expected_state and calls == []


@pytest.mark.parametrize("ctx_stream_committed", [False, True])
def test_runtime_handle_slip_stream_committed_merges_either_source(
    rt: ModuleType, tmp_path: Path, ctx_stream_committed: bool,
) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "p", "stream_committed": ctx_stream_committed}
    out: dict[str, object] = {"state": "done", "rc": 0, "text": "", "tool_events": 2}
    handled = rt.maybe_handle_native_tools_slip(
        ctx, SimpleNamespace(), out, config_path=_cfg(tmp_path, True),
        invalidate_cid_fn=lambda: None, log_fn=lambda _m: None,
        stream_committed=not ctx_stream_committed,
    )
    assert handled is False and out["state"] == "agy_error"


def test_runtime_handle_slip_retry_falls_back_to_prompt_without_full_prompt(
    rt: ModuleType, tmp_path: Path,
) -> None:
    ctx: dict[str, object] = {"emulate_tools": True, "prompt": "fallback-prompt-body"}
    out: dict[str, object] = {"state": "done", "rc": 0, "text": "", "tool_events": 2}
    handled = rt.maybe_handle_native_tools_slip(
        ctx, SimpleNamespace(), out, config_path=_cfg(tmp_path, True),
        invalidate_cid_fn=lambda: None, log_fn=lambda _m: None,
    )
    assert handled is True
    assert "fallback-prompt-body" in str(ctx["prompt"])
