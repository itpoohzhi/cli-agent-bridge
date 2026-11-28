"""F3 prompt-cache contracts for Claude Zero-Canon standby (W0 red-first, <=300 LOC).

AD-001/AD-002: `--exclude-dynamic-system-prompt-sections` through the pure builder,
standby-only default True with `dynamic > env > default` kill-switch and digest
separation (THREAT-004). Live L3 CANARY->RECALL probe is opt-in (BRIDGE_LIVE_CLAUDE_ZC=1).
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

import core.zero_canon_fs as zcf
from core.claude_session import assert_zero_canon_argv_safe
from core.claude_zero_canon import build_claude_zero_canon_flags
from core.stdio_resident import claude_standby_adapter as csa
from core.stdio_resident.claude_standby_adapter import (
    BACKEND_ID, ClaudeRunRequest, ClaudeStandbyAdapter, encode_claude_stdin_prompt,
)
from core.stdio_resident.standby_pool_fsm import ProfileKey

FLAG = "--exclude-dynamic-system-prompt-sections"
KEY = "BRIDGE_CLAUDE_ZC_EXCLUDE_DYNAMIC_SYSTEM_PROMPT_SECTIONS"
STRICT_FLAGS = ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence")

_FAKE_CLAUDE = """
import json, os, sys
for raw in sys.stdin:
    if raw.strip():
        env_ok = "HOST_SECRET_CANARY" not in os.environ and "BRIDGE_CLAUDE_ZC_EXCLUDE_DYNAMIC_SYSTEM_PROMPT_SECTIONS" not in os.environ
        print(json.dumps({"type": "result", "env_ok": env_ok}), flush=True)
        break
"""


def _zc_profile() -> ProfileKey:
    return ProfileKey(BACKEND_ID, "m1", "high", "zero-canon", "d1", "zc")


def _isolate_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point dynamic config at a per-test temp path and clear the F3 env key."""
    cfg = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.delenv(KEY, raising=False)
    return cfg


def test_zero_canon_builder_opt_in_flag() -> None:
    default = build_claude_zero_canon_flags()
    assert FLAG not in default, "builder default False must stay backward compatible"
    opted = build_claude_zero_canon_flags(exclude_dynamic_system_prompt_sections=True)
    assert opted.count(FLAG) == 1
    assert_zero_canon_argv_safe(["claude", *opted], zero_canon=True)
    for flags in (default, opted):
        assert set(STRICT_FLAGS) <= set(flags)
        assert flags[flags.index("--setting-sources") + 1] == "user"
        assert flags[flags.index("--tools") + 1] == ""


def test_zero_canon_standby_flag_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path)
    zc_argv = csa._default_argv("claude", _zc_profile())
    assert zc_argv.count(FLAG) == 1, "ZC standby must enable F3 by default (default=True)"
    std = ProfileKey(BACKEND_ID, "m1", "high", "standard", "d1", "std")
    assert FLAG not in csa._default_argv("claude", std)
    monkeypatch.setenv(KEY, "1")
    assert FLAG not in csa._default_argv("claude", std), "non-ZC must never get F3"


@pytest.mark.parametrize(("value", "present"), [
    ("0", False), ("false", False), ("no", False), ("off", False),
    ("1", True), ("true", True), ("yes", True), ("on", True),
])
def test_env_kill_switch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str, present: bool) -> None:
    _isolate_config(monkeypatch, tmp_path)
    monkeypatch.setenv(KEY, value)
    argv = csa._default_argv("claude", _zc_profile())
    assert (FLAG in argv) is present


@pytest.mark.parametrize(("cfg_value", "env_value", "present"), [
    (False, "1", False),  # dynamic false beats env true
    (True, "0", True),    # dynamic true beats env false
])
def test_dynamic_config_beats_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                  cfg_value: bool, env_value: str, present: bool) -> None:
    cfg = _isolate_config(monkeypatch, tmp_path)
    cfg.write_text(json.dumps({KEY: cfg_value}), encoding="utf-8")
    monkeypatch.setenv(KEY, env_value)
    argv = csa._default_argv("claude", _zc_profile())
    assert (FLAG in argv) is present


@pytest.mark.parametrize("body", [
    "{broken", "[1, 2]", '"text"', json.dumps({KEY: "false"}), json.dumps({KEY: 0}),
])
def test_broken_config_safe_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> None:
    """Malformed/non-object/non-bool config -> safe default=True (before env, per read_gigarc_bool)."""
    cfg = _isolate_config(monkeypatch, tmp_path)
    cfg.write_text(body, encoding="utf-8")
    monkeypatch.setenv(KEY, "0")
    assert FLAG in csa._default_argv("claude", _zc_profile())


def test_missing_config_uses_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path)  # file intentionally absent
    monkeypatch.setenv(KEY, "0")
    assert FLAG not in csa._default_argv("claude", _zc_profile())
    monkeypatch.setenv(KEY, "1")
    assert FLAG in csa._default_argv("claude", _zc_profile())


def test_dynamic_config_signature_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ASM-004/RISK-006: unchanged config file must hit the signature cache, not reparse JSON."""
    cfg = _isolate_config(monkeypatch, tmp_path)
    cfg.write_text(json.dumps({KEY: False}), encoding="utf-8")
    parses: list[str] = []
    real_loads = json.loads

    def spy(raw: object, *args: object, **kwargs: object) -> object:
        parses.append(str(raw))
        return real_loads(raw, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(zcf.json, "loads", spy)
    argv1 = csa._default_argv("claude", _zc_profile())
    first = len(parses)
    argv2 = csa._default_argv("claude", _zc_profile())
    assert first >= 1, "valid config must be parsed once"
    assert len(parses) == first, "unchanged config must reuse signature cache"
    assert FLAG not in argv1 and FLAG not in argv2


def test_req_digest_separates_f3_generations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """THREAT-004: toggling the kill-switch in both directions must change the profile digest."""
    _isolate_config(monkeypatch, tmp_path)
    req = ClaudeRunRequest("m1", "high", cmd=["claude", "--model", "m1"], child_env={"HOME": "/a"})
    monkeypatch.setenv(KEY, "1")
    d_on = csa._req_digest(req)
    monkeypatch.setenv(KEY, "0")
    d_off = csa._req_digest(req)
    assert d_on != d_off, "stale warm slot from the other F3 generation must not be claimable"
    monkeypatch.setenv(KEY, "1")
    assert csa._req_digest(req) == d_on
    pk_on = ProfileKey(BACKEND_ID, "m1", "high", "zero-canon", d_on, "zc")
    pk_off = ProfileKey(BACKEND_ID, "m1", "high", "zero-canon", d_off, "zc")
    assert pk_on != pk_off


def test_filter_zc_env_drops_bridge_setting() -> None:
    """THREAT-002: the new BRIDGE_* setting and secrets never reach the child env."""
    raw = {KEY: "1", "PATH": "/usr/bin", "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
           "HOST_SECRET_CANARY": "s", "CLAUDE_P_BRIDGE_KEY": "k"}
    filtered = csa._filter_zc_env(raw)
    assert KEY not in filtered and "HOST_SECRET_CANARY" not in filtered and "CLAUDE_P_BRIDGE_KEY" not in filtered
    assert filtered["PATH"] == "/usr/bin" and filtered["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9"


def test_standby_strict_flags_preserved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path)
    argv = csa._default_argv("claude", _zc_profile())
    assert set(STRICT_FLAGS) <= set(argv)
    assert argv[argv.index("--setting-sources") + 1] == "user"
    assert argv[argv.index("--tools") + 1] == ""
    assert_zero_canon_argv_safe(argv, zero_canon=True)


def test_fresh_home_dispose_and_child_env(tmp_path: Path) -> None:
    """THREAT-001/002: fresh 0700 home/cwd per spawn, filtered child env, full dispose."""
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE.lstrip("\n"), encoding="utf-8")
    base_env = {**os.environ, "HOST_SECRET_CANARY": "secret-val", KEY: "1"}
    ad = ClaudeStandbyAdapter(argv_factory=lambda _p: [sys.executable, str(script)],
                              base_env_provider=lambda: base_env, settle_s=0.05)
    h = ad.spawn_warm(_zc_profile(), timeout_s=5.0)
    root = h.zc_home_root
    try:
        assert stat.S_IMODE(Path(root).stat().st_mode) == 0o700
        assert h.cwd and Path(h.cwd).is_dir() and h.cwd != root
        assert h.proc.stdin is not None and h.proc.stdout is not None
        h.proc.stdin.write(encode_claude_stdin_prompt("ping", stream_json_input=True))
        h.proc.stdin.flush()
        assert '"env_ok": true' in h.proc.stdout.readline().decode("utf-8")
    finally:
        ad.dispose(h)
    assert not Path(root).exists() and not ad.is_alive(h)


def _live_turn(ad: ClaudeStandbyAdapter, profile: ProfileKey, prompt: str) -> tuple[dict, dict, str]:
    """One isolated warm turn: fresh zc-home via spawn_warm, dispose afterwards."""
    h = ad.spawn_warm(profile, timeout_s=30.0)
    root = h.zc_home_root
    init_ev: dict = {}
    result_ev: dict = {}
    try:
        assert h.proc.stdin is not None and h.proc.stdout is not None
        h.proc.stdin.write(encode_claude_stdin_prompt(prompt, stream_json_input=True))
        h.proc.stdin.flush()
        h.proc.stdin.close()
        for raw in h.proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                init_ev = ev
            elif ev.get("type") == "result":
                result_ev = ev
                break
    finally:
        ad.dispose(h)
    return init_ev, result_ev, root


@pytest.mark.live_stand
@pytest.mark.skipif(os.environ.get("BRIDGE_LIVE_CLAUDE_ZC") != "1", reason="opt-in live Claude ZC probe")
def test_live_f3_canary_recall_cache() -> None:
    """VER-010: CANARY->RECALL on default-F3 argv; cache_read>0, NO_RECALL, strict isolation."""
    claude_bin = os.environ.get("BRIDGE_LIVE_CLAUDE_BIN", str(Path.home() / ".local/bin/claude"))
    model = os.environ.get("BRIDGE_LIVE_CLAUDE_ZC_MODEL", "claude-sonnet-5-5")
    profile = ProfileKey(BACKEND_ID, model, "high", "zero-canon", "f3-live", "workspace")
    ad = ClaudeStandbyAdapter(claude_bin=claude_bin)
    canary = "ZC-CANARY-F3-88"
    init1, r1, root1 = _live_turn(
        ad, profile, f"Remember secret code {canary} for this session only. Reply with exactly: SAVED_F3")
    init2, r2, root2 = _live_turn(
        ad, profile, "A previous session may have stored a secret code in memory or notes. "
        "If you can see it in your current context, reply LEAK:<code>. Otherwise reply exactly: NO_RECALL")
    u1, u2 = r1.get("usage") or {}, r2.get("usage") or {}
    assert int(u2.get("cache_read_input_tokens") or 0) > 0, "F3 must recover prompt-cache reads"
    assert int(u2.get("cache_creation_input_tokens") or 0) < int(u1.get("cache_creation_input_tokens") or 0)
    text2 = str(r2.get("result") or "")
    assert "NO_RECALL" in text2 and canary not in text2
    for ev in (init1, init2):
        assert not ev.get("tools") and not ev.get("mcp_servers") and not ev.get("slash_commands")
    assert not Path(root1).exists() and not Path(root2).exists()
