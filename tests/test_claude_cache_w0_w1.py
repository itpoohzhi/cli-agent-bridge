"""Wave 0 + Wave 1 regressions: claude cache accounting, wire flag, redaction, std isolation."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters import stdio_resident_runtime as runtime
from core import claude_bridge_spool_emit as spool
from core import http_usage, log_redaction, usage_wire
from core.stdio_resident import claude_driver, codex_std_home

_build_event = getattr(spool, "_build_event")
_wire_flag = getattr(http_usage, "_wire_cache_creation_enabled")
_resolve_cwd = getattr(runtime, "_resolve_default_cwd")
_CACHE_FIELDS = ("cache_creation_input_tokens", "cache_read_input_tokens",
                 "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
_SENTINEL = {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Deterministic defaults: stub claude_prompt reader, clear env, claude std flags off."""
    mod = types.ModuleType("core.claude_prompt")
    setattr(mod, "wire_cache_creation_enabled", lambda: False)
    monkeypatch.setitem(sys.modules, "core.claude_prompt", mod)
    monkeypatch.delenv(http_usage.WIRE_CACHE_CREATION_ENV, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_FLAGS_PATH", str(tmp_path / "no-dyn.json"))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "no-dyn.json"))
    for flag in (
        codex_std_home.CLAUDE_STD_STRICT_MCP_FLAG,
        codex_std_home.CLAUDE_STD_DISABLE_SLASH_COMMANDS_FLAG,
        codex_std_home.CLAUDE_STD_NEUTRAL_CWD_FLAG,
        codex_std_home.CLAUDE_STD_DISABLE_USER_SETTINGS_FLAG,
    ):
        monkeypatch.delenv(flag, raising=False)


def _turn(**over: Any) -> Any:
    return SimpleNamespace(model="claude-sonnet-4", chat_digest="d" * 20, **over)


def _usage(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"input_tokens": 2, "output_tokens": 5,
                            "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}
    base.update(over)
    return base


def _event(usage: dict[str, Any]) -> dict[str, Any]:
    out = {"state": "done", "rc": 0, "text": "hi", "usage": usage}
    return cast(dict[str, Any], _build_event(_turn(), out, 0.5))


def _real_tu() -> Any:
    tu = usage_wire.turn_usage_from_wire(
        {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
         "prompt_tokens_details": {"cached_tokens": 80},
         "cache_creation_input_tokens": 15}, "test")
    assert tu is not None
    return tu


def _variant(**over: Any) -> Any:
    tu = _real_tu()
    data = {f: getattr(tu, f, None) for f in (
        "prompt_tokens", "completion_tokens", "total_tokens",
        "cache_read_tokens", "cache_creation_tokens", "reasoning_tokens")}
    data.update(over)
    return SimpleNamespace(**data)


def _driver() -> Any:
    try:
        return claude_driver.ClaudeStreamJsonDriver()
    except TypeError:
        return claude_driver.ClaudeStreamJsonDriver.__new__(claude_driver.ClaudeStreamJsonDriver)


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(spool, "bridge_telemetry_enabled", lambda: True)
    monkeypatch.setattr(spool, "_get_emitter", lambda: SimpleNamespace(
        emit=lambda event: events.append(event) or True))
    return events


def test_anthropic_uncached_tail_normalized() -> None:
    ev = _event(_usage())
    assert (ev["prompt_tokens"], ev["completion_tokens"]) == (122, 5)
    assert (ev["cached_tokens"], ev["cache_creation_tokens"]) == (100, 20)
    assert ev["total_tokens"] == 127 and ev["usage_present"] is True
    assert _event(_usage(total_tokens=999))["total_tokens"] == 999
    for empty in ({}, {"cache_read_input_tokens": 7}, {"input_tokens": 0}):
        zero = _event(empty)
        assert zero["prompt_tokens"] == 0 and zero["total_tokens"] == 0


def test_openai_prompt_tokens_not_double_counted() -> None:
    ev = _event({"prompt_tokens": 122, "completion_tokens": 5,
                 "cached_tokens": 100, "cache_creation_input_tokens": 20})
    assert ev["prompt_tokens"] == 122 and ev["total_tokens"] == 127


@pytest.mark.parametrize("over", [{"hub_proxied": True}, {"skip_spool_emit": True},
                                  {"hub_proxied": 1}, {"hub_proxied": "yes"}])
def test_proxied_turn_skips_spool(rec: list[dict[str, Any]], over: dict[str, Any]) -> None:
    assert spool.emit_claude_p_turn(_turn(**over), {"usage": _usage()}, 0.1) is False
    assert rec == []


def test_direct_turn_emits_once(rec: list[dict[str, Any]]) -> None:
    assert spool.emit_claude_p_turn(_turn(), {"usage": _usage()}, 0.25) is True
    assert len(rec) == 1 and rec[0]["prompt_tokens"] == 122 and rec[0]["total_ms"] == 250.0


def test_turn_wire_default_shape_unchanged() -> None:
    wire = usage_wire.build_turn_wire_usage(_real_tu())
    assert "cache_creation_input_tokens" not in wire
    assert wire["prompt_tokens"] == 100 and wire["total_tokens"] == 110
    assert wire["prompt_tokens_details"] == {"cached_tokens": 80}


@pytest.mark.parametrize("value", [15, 0])
def test_turn_wire_flag_on_exposes_creation(value: int) -> None:
    tu = cast(Any, _variant(cache_creation_tokens=value))
    wire = usage_wire.build_turn_wire_usage(tu, include_cache_creation=True)
    assert wire["cache_creation_input_tokens"] == value and wire["total_tokens"] == 110


@pytest.mark.parametrize("value", [None, -1, True, "12", 1.5])
def test_turn_wire_invalid_creation_omitted(value: Any) -> None:
    tu = cast(Any, _variant(cache_creation_tokens=value))
    wire = usage_wire.build_turn_wire_usage(tu, include_cache_creation=True)
    assert "cache_creation_input_tokens" not in wire


@pytest.mark.parametrize("raw,expected", [
    (None, False), ("1", True), ("true", True), ("YES", True), ("on", True), (" true ", True),
    ("0", False), ("off", False), ("", False), ("2", False)])
def test_wire_flag_env(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: bool) -> None:
    if raw is not None:
        monkeypatch.setenv(http_usage.WIRE_CACHE_CREATION_ENV, raw)
    assert _wire_flag() is expected


def test_wire_flag_reader_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = sys.modules["core.claude_prompt"]
    monkeypatch.setattr(stub, "wire_cache_creation_enabled", lambda: True)
    assert _wire_flag() is True
    monkeypatch.delattr(stub, "wire_cache_creation_enabled")
    assert _wire_flag() is False
    monkeypatch.setenv(http_usage.WIRE_CACHE_CREATION_ENV, "1")
    assert _wire_flag() is True


@pytest.mark.parametrize("mode", ["nonstream", "sse", "error"])
@pytest.mark.parametrize("enabled", [False, True])
def test_call_sites_pass_flag(monkeypatch: pytest.MonkeyPatch, mode: str, enabled: bool) -> None:
    seen: dict[str, Any] = {}

    def spy(usage: Any, **kw: Any) -> dict[str, Any]:
        seen.update(kw)
        return dict(_SENTINEL)

    monkeypatch.setattr(http_usage, "build_turn_wire_usage", spy)
    monkeypatch.setattr(http_usage, "_wire_cache_creation_enabled", lambda: enabled)
    out = {"turn_usage": _real_tu()}
    legacy = lambda a, b, c: dict(_SENTINEL)  # noqa: E731
    wire: Any
    if mode == "nonstream":
        wire = http_usage.nonstream_wire_usage(out, legacy)
    elif mode == "sse":
        meta = http_usage.SseUsageMeta("c", 1, "m", "stop")
        chunk = http_usage.sse_usage_chunk(out, meta, legacy)
        assert chunk is not None
        wire = json.loads(chunk.removeprefix("data: ").strip())["usage"]
    else:
        wire = http_usage.error_wire_usage(out, legacy_wire_fn=legacy, counter_fn=lambda v: 0)
    assert wire == _SENTINEL and seen == {"include_cache_creation": enabled}


@pytest.mark.parametrize("name", _CACHE_FIELDS)
def test_cache_names_are_safe_tokens(name: str) -> None:
    assert name in log_redaction.SYSTEM_REASON_CODES


def _redactor() -> Any:
    secret = "abcdefghij0123456789abcdefghij"
    for obj in vars(log_redaction).values():
        if not isinstance(obj, types.FunctionType) or obj.__module__ != log_redaction.__name__:
            continue
        try:
            out = obj("api_key=" + secret)
        except Exception:
            continue
        if isinstance(out, str) and secret not in out:
            return obj
    return None


def test_redaction_keeps_cache_names_masks_secrets() -> None:
    fn = _redactor()
    if fn is None:
        pytest.skip("no public redaction callable exposed")
    out = str(fn("cache_creation_input_tokens=123 cache_read_input_tokens=45 "
                 "ephemeral_5m_input_tokens=6 ephemeral_1h_input_tokens=7 "
                 "api_key=abcdefghij0123456789abcdefghij Bearer zzzzzzzzzzzzzzzzzzzzzzzz"))
    for name in _CACHE_FIELDS:
        assert name in out
    assert "cache_creation_input_tokens=123" in out and "***=" not in out
    assert "abcdefghij0123456789abcdefghij" not in out
    assert "zzzzzzzzzzzzzzzzzzzzzzzz" not in out


@pytest.mark.parametrize("reader,const", [
    ("is_claude_std_strict_mcp_enabled", "CLAUDE_STD_STRICT_MCP_FLAG"),
    ("is_claude_std_disable_slash_commands_enabled", "CLAUDE_STD_DISABLE_SLASH_COMMANDS_FLAG"),
    ("is_claude_std_neutral_cwd_enabled", "CLAUDE_STD_NEUTRAL_CWD_FLAG"),
    ("is_claude_std_disable_user_settings_enabled", "CLAUDE_STD_DISABLE_USER_SETTINGS_FLAG"),
])
def test_flag_readers_default_off(tmp_path: Path, reader: str, const: str) -> None:
    flag = getattr(codex_std_home, const)
    assert flag == f"BRIDGE_{const.removesuffix('_FLAG')}_ENABLED"
    fn, cfg = getattr(codex_std_home, reader), tmp_path / "dynamic_config.json"
    assert fn({}, cfg) is False
    assert fn({flag: "1"}, cfg) is True
    assert fn({flag: "0"}, cfg) is False


def test_empty_mcp_config_file_stable_private() -> None:
    path = Path(codex_std_home.ensure_empty_mcp_config_file())
    assert path == Path(codex_std_home.ensure_empty_mcp_config_file())
    assert path.name == "empty-mcp.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    mtime = path.stat().st_mtime_ns
    codex_std_home.ensure_empty_mcp_config_file()
    assert path.stat().st_mtime_ns == mtime
    path.write_text("garbage", encoding="utf-8")
    codex_std_home.ensure_empty_mcp_config_file()
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


@pytest.mark.parametrize("options", [
    {}, {"strict_mcp_config": False, "disable_slash_commands": False}])
def test_build_argv_default_unchanged(options: dict[str, Any]) -> None:
    argv = _driver().build_argv(["claude"], options)
    assert argv == ["claude", "--print", "--input-format", "stream-json",
                    "--output-format", "stream-json"]


@pytest.mark.parametrize("via", ["flag", "option"])
def test_std_isolation_flags(monkeypatch: pytest.MonkeyPatch, via: str) -> None:
    options: dict[str, Any] = {}
    if via == "flag":
        monkeypatch.setenv(codex_std_home.CLAUDE_STD_STRICT_MCP_FLAG, "1")
        monkeypatch.setenv(codex_std_home.CLAUDE_STD_DISABLE_SLASH_COMMANDS_FLAG, "1")
    else:
        options = {"strict_mcp_config": True, "disable_slash_commands": True}
    argv = _driver().build_argv(["claude"], options)
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--mcp-config",
                 "--exclude-dynamic-system-prompt-sections"):
        assert argv.count(flag) == 1
    assert argv[argv.index("--mcp-config") + 1].endswith("empty-mcp.json")
    assert "True" not in argv


def test_strict_mcp_keeps_preexisting_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(codex_std_home.CLAUDE_STD_STRICT_MCP_FLAG, "1")
    argv = _driver().build_argv(
        ["claude", "--strict-mcp-config", "--mcp-config", "/tmp/host.json",
         "--exclude-dynamic-system-prompt-sections"], {})
    assert argv.count("--mcp-config") == 1 and "/tmp/host.json" in argv
    assert argv.count("--strict-mcp-config") == 1
    assert argv.count("--exclude-dynamic-system-prompt-sections") == 1
    assert "--disable-slash-commands" not in argv


@pytest.mark.parametrize("mcp", ["--mcp-config", "--mcp-config=/tmp/host.json"])
def test_zero_canon_argv_no_mcp_duplicates(mcp: str) -> None:
    argv = ["claude", "--print", mcp] + ([] if "=" in mcp else ["/tmp/host.json"])
    try:
        out = _driver().build_zero_canon_argv(argv)
    except ValueError:
        return  # fail-closed zero-canon policy is also acceptable
    assert out.count("--mcp-config") <= 1 and "/tmp/host.json" not in out


@pytest.fixture
def settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    return tmp_path / "settings.json"


def test_filtered_settings_private_rotates(settings_home: Path) -> None:
    settings_home.write_text(json.dumps({"env": {"HTTP_PROXY": "proxy", "CLAUDE_CODE_OAUTH_TOKEN": "secret"}, "hooks": {}}))
    path = Path(str(codex_std_home.ensure_claude_std_filtered_settings_file()))
    assert str(path) == codex_std_home.claude_std_filtered_settings_path()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert set(json.loads(path.read_text())) == {"env"}
    stamp = path.stat().st_mtime_ns
    codex_std_home.ensure_claude_std_filtered_settings_file()
    assert path.stat().st_mtime_ns == stamp
    settings_home.write_text('{"env":{"HTTP_PROXY":"rotated"}}')
    codex_std_home.ensure_claude_std_filtered_settings_file()
    assert json.loads(path.read_text())["env"]["HTTP_PROXY"] == "rotated"


@pytest.mark.parametrize("bad", ["symlink", "json", "array"])
def test_settings_fail_closed(settings_home: Path, bad: str) -> None:
    if bad == "symlink":
        settings_home.symlink_to(settings_home.parent / "missing")
    else:
        settings_home.write_text("{" if bad == "json" else "[]")
    with pytest.raises((OSError, ValueError)):
        codex_std_home.ensure_claude_std_filtered_settings_file()
    argv = _driver().build_argv(["claude"], {"disable_user_settings": True})
    assert "--setting-sources" not in argv


@pytest.mark.parametrize("base,options", [
    (["--setting-sources", "project"], {}),
    (["--setting-sources=user"], {}),
    ([], {"setting_sources": "project"}),
    ([], {"--setting-sources": "project"}),
])
def test_explicit_sources(settings_home: Path, base: list[str], options: dict[str, Any]) -> None:
    argv = _driver().build_argv(["claude", *base], {"disable_user_settings": True, **options})
    assert "" not in argv and "--settings" not in argv


@pytest.mark.parametrize("base,options", [
    ([], {"setting-sources": "project"}),
    ([], {"settings": "/custom/s.json"}),
])
def test_explicit_option_settings(settings_home: Path, base: list[str],
                                  options: dict[str, Any]) -> None:
    settings_home.write_text('{"env":{"HTTP_PROXY":"proxy"}}')
    argv = _driver().build_argv(["claude", *base], {"disable_user_settings": True, **options})
    assert argv.count("--setting-sources") == 1
    assert argv.count("--settings") <= 1
    assert codex_std_home.claude_std_filtered_settings_path() not in argv


def test_missing_and_explicit_settings(settings_home: Path) -> None:
    driver = _driver()
    argv = driver.build_argv(["claude"], {"disable_user_settings": True})
    assert argv[-2:] == ["--setting-sources", ""]
    assert "--settings" not in argv
    settings_home.write_text("{")
    argv = driver.build_argv(["claude", "--settings", "/custom/s.json"], {"disable_user_settings": True})
    assert argv.count("--settings") == 1 and "/custom/s.json" in argv
    assert argv[-2:] == ["--setting-sources", ""]


def test_zero_canon_settings_defense(settings_home: Path) -> None:
    settings_home.write_text('{"env":{"HTTP_PROXY":"proxy"}}')
    driver = _driver()
    opts = {"disable_user_settings": True}
    standard = driver.build_argv(["claude"], opts)
    owned = codex_std_home.claude_std_filtered_settings_path()
    assert owned in standard
    assert "--settings" not in driver.build_zero_canon_argv(standard)
    assert "--settings" not in driver.build_zero_canon_argv(["claude", f"--settings={owned}"])
    skipped = driver.build_argv(["claude"], {**opts, "review_profile": "Zero-Canon"})
    assert "--settings" not in skipped and "--review-profile" not in skipped
    driver.build_zero_canon_argv(skipped)
    for args in (["--settings", "/custom/s.json"], ["--settings=/custom/s.json"]):
        with pytest.raises(ValueError, match="forbidden_claude_zero_canon_flags:--settings"):
            driver.build_zero_canon_argv(["claude", *args])


@pytest.fixture
def neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "create_neutral_fallback_cwd", lambda key: f"/neutral/{key}")
    monkeypatch.setattr(runtime, "is_zero_canon_profile", lambda profile: profile == "zc")
    monkeypatch.setattr(runtime, "is_codex_std_neutral_cwd_enabled", lambda: False)
    monkeypatch.setattr(runtime, "is_claude_std_neutral_cwd_enabled", lambda: False)


@pytest.mark.parametrize("adapter,claude_on,codex_on,profile,want_neutral", [
    ("claude-p", False, False, "standard", False),
    ("claude-p", True, False, "standard", True),
    ("claude-p", True, False, "zc", False),
    ("codex", False, True, "standard", True),
    ("codex", True, False, "standard", False),
    ("claude-p", False, True, "standard", False)])
def test_default_cwd_isolation(neutral: None, monkeypatch: pytest.MonkeyPatch, adapter: str,
                               claude_on: bool, codex_on: bool, profile: str,
                               want_neutral: bool) -> None:
    monkeypatch.setattr(runtime, "is_claude_std_neutral_cwd_enabled", lambda: claude_on)
    monkeypatch.setattr(runtime, "is_codex_std_neutral_cwd_enabled", lambda: codex_on)
    want = "/neutral/k" if want_neutral else os.getcwd()
    assert _resolve_cwd(adapter, "", profile, "k") == want
    assert _resolve_cwd(adapter, "/explicit", profile, "k") == "/explicit"
