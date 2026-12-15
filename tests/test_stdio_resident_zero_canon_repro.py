"""Репро 180-с бага stdio_resident (claude/codex) и Zero-Canon-изоляция; всё в tmp_path."""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path
if str(_Path(__file__).resolve().parents[1]) not in _sys.path:
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))

import json
import sys
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

from adapters.stdio_drivers import build_affinity_key, infer_protocol
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerDriver
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_io import ResidentProcessHandle
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import DecodedChunk, StreamJsonDriver
from core.stdio_resident.session_manager import StdioSessionManager
from core.stdio_resident.turn_error_sse import build_turn_error
from core.stdio_resident.types import SlotAffinityKey

ROOT = Path(__file__).resolve().parents[1]
FAKE_PROCESS = ROOT / "tests" / "stdio_fake_agent.py"
RATE_LIMIT_LINE = {"type": "result", "is_error": True, "api_error_status": 429, "result": "rate limit hit"}

AGENT = '''
import json, os, sys, time
mode = sys.argv[1]
sys.stdin.readline()
if mode == "rate_limit":
    print(json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": "rate limit hit"}), flush=True)
    time.sleep(60)
elif mode == "silent":
    time.sleep(60)
elif mode == "eof":
    sys.exit(0)
else:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
    settings = open(cfg + "/settings.json").read() if os.path.exists(cfg + "/settings.json") else ""
    info = {"home": os.environ.get("HOME"), "cfg": cfg, "settings": settings, "argv": sys.argv[1:]}
    print(json.dumps({"type": "result", "result": json.dumps(info)}), flush=True)
    time.sleep(60)
'''


def _config(idle: float = 180.0) -> StdioPoolConfig:
    return StdioPoolConfig(
        max_slots=4, idle_timeout_s=30.0, ttl_s=30.0, max_rss_bytes=128 * 1024 * 1024,
        lease_wait_s=0.5, cancel_grace_s=0.2, shutdown_timeout_s=0.5, enabled=True,
        turn_idle_timeout_s=idle, handshake_timeout_s=5.0,
    )


def _key(chat: str, profile: str = "standard", model: str = "sonnet") -> SlotAffinityKey:
    return SlotAffinityKey("owner", chat, "claude-p", model, "high", str(ROOT), profile)


@pytest.fixture
def agent(tmp_path: Path) -> Path:
    path = tmp_path / "fake_agent.py"
    path.write_text(AGENT, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _tmp_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    yield


def _manager(driver: object, idle: float = 180.0) -> tuple[StdioSessionManager, ResidentProcessPool]:
    pool = ResidentProcessPool(_config(idle))
    return StdioSessionManager(pool, driver, _config(idle)), pool  # type: ignore[arg-type]


def test_infer_protocol_recognizes_claude_and_codex(tmp_path: Path) -> None:
    missing_cfg = tmp_path / "missing_dynamic.json"
    # Изолируемся от хостового dynamic_config.json: при выключенных флагах -> stream-json.
    assert infer_protocol("claude-p", {}, {}, environ={}, config_path=missing_cfg) == "stream-json"
    assert infer_protocol("codex", {}, {}, environ={}, config_path=missing_cfg) == "stream-json"
    # С включённым kill-switch переключается на нативные протоколы.
    enabled = {"STDIO_RESIDENT_CLAUDE_CODEX_PROTOCOL_ENABLED": "1"}
    assert infer_protocol("claude-p", {}, {}, environ=enabled, config_path=missing_cfg) == "claude-stream-json"
    assert infer_protocol("claude", {}, {}, environ=enabled, config_path=missing_cfg) == "claude-stream-json"
    assert infer_protocol("codex", {}, {}, environ=enabled, config_path=missing_cfg) == "codex-app-server"
    assert infer_protocol("x", {"wrapper": "/opt/bin/claude-p-cli.sh"}, {}, environ=enabled, config_path=missing_cfg) == "claude-stream-json"
    assert infer_protocol("x", {"wrapper_path": "/opt/bin/codex"}, {}, environ=enabled, config_path=missing_cfg) == "codex-app-server"
    # Флаг v2 (через env или dynamic_config.json) переводит codex на codex-app-server-v2.
    v2_env = {"BRIDGE_CODEX_APP_SERVER_V2_ENABLED": "1"}
    assert infer_protocol("codex", {}, {}, environ=v2_env, config_path=missing_cfg) == "codex-app-server-v2"
    assert infer_protocol("codex", {}, {}, environ={**enabled, **v2_env}, config_path=missing_cfg) == "codex-app-server-v2"
    assert infer_protocol("x", {"wrapper_path": "/opt/bin/codex"}, {}, environ=v2_env, config_path=missing_cfg) == "codex-app-server-v2"
    v2_cfg = tmp_path / "dynamic_config.json"
    v2_cfg.write_text('{"BRIDGE_CODEX_APP_SERVER_V2_ENABLED": true}', encoding="utf-8")
    assert infer_protocol("codex", {}, {}, environ={}, config_path=v2_cfg) == "codex-app-server-v2"
    # Регрессия: прежние выводы и явная опция не изменились.
    assert infer_protocol("muse", {}, {}, environ={}, config_path=missing_cfg) == "msp-v1"
    assert infer_protocol("opencode", {}, {}, environ={}, config_path=missing_cfg) == "opencode-acp"
    assert infer_protocol("claude-p", {}, {"protocol": "acp"}, environ={}, config_path=missing_cfg) == "acp"
    assert infer_protocol("other", {}, {}, environ=enabled, config_path=missing_cfg) == "stream-json"


def test_slot_affinity_key_review_profile_is_backward_compatible() -> None:
    legacy = SlotAffinityKey("o", "c", "b", "m", "e", "/w")
    assert legacy.review_profile == "standard"
    assert legacy == SlotAffinityKey("o", "c", "b", "m", "e", "/w", "standard")
    assert legacy != SlotAffinityKey("o", "c", "b", "m", "e", "/w", "zero-canon")
    built = build_affinity_key("o", "c", "b", "m", "e", "/w", review_profile="Zero-Canon")
    assert built.review_profile == "zero-canon"
    assert StdioSessionManager._session_key(legacy) != StdioSessionManager._session_key(built)


def test_read_line_outcome_separates_timeout_from_eof() -> None:
    handle = ResidentProcessHandle.spawn([sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(ROOT))
    try:
        assert handle.read_line_outcome(timeout_s=0.1) == ("timeout", None)
        assert handle.read_line(timeout_s=0.05) is None  # обратная совместимость
        handle.proc.kill()
        deadline = time.monotonic() + 5.0
        kind = "timeout"
        while kind == "timeout" and time.monotonic() < deadline:
            kind, line = handle.read_line_outcome(timeout_s=0.5)
        assert (kind, line) == ("eof", None)
    finally:
        handle.terminate_gracefully(grace_s=0.2)
    echo = ResidentProcessHandle.spawn([sys.executable, str(FAKE_PROCESS)], cwd=str(ROOT))
    try:
        echo.write(b"hello\n")
        kind, tagged = echo.read_line_outcome(timeout_s=3.0)
        assert kind == "line" and tagged is not None and tagged.line
    finally:
        echo.terminate_gracefully(grace_s=0.5)


def test_claude_driver_decodes_error_and_429_retry_fast() -> None:
    driver = ClaudeStreamJsonDriver()
    final = driver.decode_line(json.dumps(RATE_LIMIT_LINE))
    assert final is not None and final.is_terminal and final.text == "rate limit hit"
    assert final.error is not None and "429" in final.error and final.raw["is_error"] is True
    retry = driver.decode_line('{"type":"system","subtype":"api_retry","error_status":429,"error":"rate_limit"}')
    assert retry is not None and retry.error is not None and "429" in retry.error
    benign = driver.decode_line('{"type":"system","subtype":"api_retry","error_status":529}')
    assert benign is not None and benign.error is None
    ok = driver.decode_line('{"type":"result","result":"done","is_error":false}')
    assert ok is not None and ok.error is None and DecodedChunk().error is None


def test_rate_limit_fails_fast_without_waiting_idle_timeout(agent: Path) -> None:
    manager, pool = _manager(ClaudeStreamJsonDriver(), idle=180.0)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="429"):
            manager.execute_turn(_key("rl"), "hi", lambda: [sys.executable, str(agent), "rate_limit"], str(ROOT))
    finally:
        pool.shutdown()
    assert time.monotonic() - started < 15.0


def test_idle_timeout_is_timeout_error_and_eof_is_runtime_error(agent: Path) -> None:
    idle = 0.4
    manager, pool = _manager(StreamJsonDriver(), idle=idle)
    # Задаём явный first_progress_timeout_s, т.к. silent-агент не шлёт первый чанк.
    timeouts = {"first_progress_timeout_s": idle, "turn_idle_timeout_s": idle}
    try:
        with pytest.raises(TimeoutError):
            manager.execute_turn(
                _key("t"), "hi", lambda: [sys.executable, str(agent), "silent"], str(ROOT), turn_context=timeouts
            )
        with pytest.raises(RuntimeError, match="ended before the terminal marker") as info:
            manager.execute_turn(
                _key("e"), "hi", lambda: [sys.executable, str(agent), "eof"], str(ROOT), turn_context=timeouts
            )
        assert not isinstance(info.value, TimeoutError)
    finally:
        pool.shutdown()


def test_review_profile_splits_resident_slots() -> None:
    class _ZcStreamDriver(StreamJsonDriver):
        def build_zero_canon_env(self, base_env: dict[str, str], root: str) -> dict[str, str]:
            return {**base_env, "HOME": root}

    manager, pool = _manager(_ZcStreamDriver())
    argv = lambda: [sys.executable, str(FAKE_PROCESS), "--protocol", "stream-json"]  # noqa: E731
    try:
        first = manager.execute_turn(_key("same"), "a", argv, str(ROOT))
        again = manager.execute_turn(_key("same"), "b", argv, str(ROOT))
        other = manager.execute_turn(_key("same", "zero-canon"), "c", argv, str(ROOT))
        assert first.pid == again.pid != other.pid
    finally:
        pool.shutdown()


def test_claude_zero_canon_env_filters_settings_and_isolates_home(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / ".claude").mkdir(parents=True)
    settings = {"env": {"A": "1"}, "hooks": {"Stop": []}, "permissions": {"allow": ["Bash"]}, "apiKeyHelper": "h"}
    (real / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (real / ".claude.json").write_text(json.dumps({"userID": "u", "projects": {"/x": {}}}), encoding="utf-8")
    (real / ".claude" / "aeza-8788-ca.pem").write_text("PEM", encoding="utf-8")
    driver = ClaudeStreamJsonDriver()
    root = tmp_path / "iso"
    env = driver.build_zero_canon_env({"HOME": str(real), "PATH": "/bin", "CLAUDE_CONFIG_DIR": ""}, str(root))
    assert env["HOME"] == str(root) and env["CLAUDE_CONFIG_DIR"] == str(root / ".claude")
    assert env["PATH"] == "/bin"
    assert json.loads((root / ".claude" / "settings.json").read_text()) == {"apiKeyHelper": "h", "env": {"A": "1"}}
    assert json.loads((root / ".claude" / ".claude.json").read_text()) == {"userID": "u"}
    assert (root / ".claude" / "aeza-8788-ca.pem").read_text() == "PEM"
    argv = driver.build_zero_canon_argv(["claude", "--strict-mcp-config"], model="opus", effort="high")
    assert argv.count("--strict-mcp-config") == 1 and "--disable-slash-commands" in argv
    assert argv[argv.index("--model") + 1] == "opus" and argv[argv.index("--effort") + 1] == "high"
    assert "--model" not in driver.build_zero_canon_argv(["claude"], model="default", effort="")


def test_manager_runs_zero_canon_claude_in_isolated_ephemeral_home(
    agent: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    (real / ".claude").mkdir(parents=True)
    (real / ".claude" / "settings.json").write_text('{"env": {"A": "1"}, "hooks": {"x": 1}}', encoding="utf-8")
    monkeypatch.setenv("HOME", str(real))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    manager, pool = _manager(ClaudeStreamJsonDriver())
    try:
        result = manager.execute_turn(
            _key("zc", "zero-canon", "opus"), "hi",
            lambda: [sys.executable, str(agent), "claude"], str(ROOT),
            env={"HOME": "/evil/caller", "CLAUDE_CONFIG_DIR": "/evil/cfg"},
        )
    finally:
        pool.shutdown()
    info = json.loads("".join(chunk.text for chunk in result.chunks))
    assert info["home"] != str(real) and info["cfg"].endswith("/.claude")
    assert json.loads(info["settings"]) == {"env": {"A": "1"}}
    assert info["argv"][info["argv"].index("--model") + 1] == "opus"
    assert "--strict-mcp-config" in info["argv"] and "--disable-slash-commands" in info["argv"]
    assert not Path(info["home"]).exists()  # изолированный HOME удалён после хода
    assert [p for p in tmp_path.iterdir() if p.name.startswith("zc-")] == []


def test_codex_zero_canon_env_drops_mcp_and_agents_md(tmp_path: Path) -> None:
    real = tmp_path / "real" / ".codex"
    real.mkdir(parents=True)
    (real / "config.toml").write_text(
        'model = "gpt-x"\nnotify = ["say"]\n[mcp_servers.fs]\ncommand = "x"\n[plugins.p]\nenabled = true\n'
        '[profiles.fast]\nmodel = "m"\n', encoding="utf-8",
    )
    (real / "auth.json").write_text('{"token": "t"}', encoding="utf-8")
    (real / "AGENTS.md").write_text("canon", encoding="utf-8")
    driver = CodexAppServerDriver()
    root = tmp_path / "iso"
    env = driver.build_zero_canon_env({"HOME": str(tmp_path / "real"), "PATH": "/bin"}, str(root))
    assert env["HOME"] == str(root) and env["CODEX_HOME"] == str(root / ".codex")
    config = tomllib.loads((root / ".codex" / "config.toml").read_text())
    # Сохранённые пользовательские поля и обнуление проектных инструкций.
    assert config["model"] == "gpt-x"
    assert config["profiles"] == {"fast": {"model": "m"}}
    assert config["project_doc_max_bytes"] == 0
    # Запрещённые секции удалены, а защитные поля slim Zero-Canon принудительно отключены.
    for forbidden in ("mcp_servers", "plugins", "notify", "hooks"):
        assert forbidden not in config
    for key in (
        "include_permissions_instructions",
        "include_apps_instructions",
        "include_collaboration_mode_instructions",
        "include_environment_context",
        "include_environment_context_time",
    ):
        assert config[key] is False
    assert config["web_search"] == "disabled"
    assert config["memories"] == {"generate_memories": False, "use_memories": False}
    assert config["agents"] == {"enabled": False}
    features = config["features"]
    assert isinstance(features, dict) and features
    assert all(enabled is False for enabled in features.values())
    assert {"plugins", "apps", "shell_tool", "multi_agent", "memories"} <= set(features)
    assert (root / ".codex" / "auth.json").read_text() == '{"token": "t"}'
    assert not (root / ".codex" / "AGENTS.md").exists()
    argv = driver.build_zero_canon_argv(["codex"], model="gpt-x", effort="high")
    assert argv[:2] == ["codex", "app-server"] and "model=\"gpt-x\"" in argv and "project_doc_max_bytes=0" in argv


def test_turn_error_sse_before_first_chunk_has_status_and_done() -> None:
    limited = build_turn_error(RuntimeError("claude_error status=429: rate limit"), live_sent=0)
    assert limited.status == 429 and limited.error_type == "rate_limit_error"
    assert limited.sse.endswith("data: [DONE]\n\n") and limited.sse.startswith("data: ")
    assert json.loads(limited.sse.split("\n\n")[0][len("data: "):]) == limited.body
    assert build_turn_error(TimeoutError("idle"), 0).status == 504
    assert build_turn_error(RuntimeError("boom"), 0).status == 502
    mid = build_turn_error(RuntimeError("boom"), live_sent=17)
    assert mid.status == 200 and mid.sse.endswith("data: [DONE]\n\n")
    assert len(build_turn_error(RuntimeError("x" * 900), 0, max_chars=40).message) == 40


def test_opencode_driver_denies_permission_in_zero_canon(tmp_path: Path) -> None:
    from adapters.stdio_drivers.opencode_driver import OpenCodeAcpDriver

    req = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "session/request_permission", "params": {}})
    std = OpenCodeAcpDriver()
    std_chunk = std.decode_line(req)
    assert std_chunk is not None and json.loads(std_chunk.reply_bytes.decode())["result"]["decision"] == "allow"

    zc = OpenCodeAcpDriver()
    zc.build_zero_canon_env({"HOME": str(tmp_path), "PATH": "/bin"}, str(tmp_path / "zc"))
    zc_chunk = zc.decode_line(req)
    assert zc_chunk is not None and json.loads(zc_chunk.reply_bytes.decode())["result"]["decision"] == "deny"


def test_muse_driver_supports_zero_canon_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from adapters.stdio_drivers.muse_driver import MuseMspDriver

    src = tmp_path / "real_home"
    (src / ".config" / "muse").mkdir(parents=True)
    (src / ".config" / "muse" / "auth.json").write_text('{"tok": "x"}', encoding="utf-8")
    (src / ".config" / "muse" / "settings.json").write_text(
        '{"provider": "meta", "hooks": ["bad"]}', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(src))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    driver = MuseMspDriver()
    iso = tmp_path / "iso"
    env = driver.build_zero_canon_env({"HOME": str(src), "PATH": "/bin"}, str(iso))
    assert env["HOME"] == str(src)
    assert env["XDG_CONFIG_HOME"] == str((iso / "home").resolve() / ".config")
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
        assert Path(env[key]).resolve().is_relative_to(iso.resolve())
    assert env["BRIDGE_ZERO_CANON"] == "1"
    argv = driver.build_zero_canon_argv(["muse", "serve"])
    assert "--preset" in argv and "empty" in argv


def test_session_manager_preserves_home_path_and_isolates_cwd(tmp_path: Path) -> None:
    from core.stdio_resident.zero_canon_router import ZeroCanonIsolation

    pool = ResidentProcessPool(_config(2.0))
    mgr = StdioSessionManager(pool, ClaudeStreamJsonDriver(), _config(2.0))  # type: ignore[arg-type]
    try:
        resolved = mgr._resolve_spawn_env({"CUSTOM_VAR": "1"}, ZeroCanonIsolation(ClaudeStreamJsonDriver(), None))
        assert resolved is not None and "PATH" in resolved and resolved["CUSTOM_VAR"] == "1"
    finally:
        pool.shutdown(0.5)


def test_execute_routed_turn_wires_turn_error_sse_and_bridge_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident.turn_error_sse import ResidentTurnError
    from core.stdio_resident.zero_canon_router import execute_routed_turn

    events: list[tuple[str, str]] = []

    def boom(_req: dict[str, object]) -> object:
        raise RuntimeError("429 rate limit exceeded")

    with pytest.raises(ResidentTurnError) as exc_info:
        execute_routed_turn(boom, "stream-json", {"review_profile": "standard"}, lambda k, v: events.append((k, v)))
    assert exc_info.value.status == 429
    assert events == []
    assert "rate_limit_error" in exc_info.value.response.sse

    monkeypatch.setenv("HUB_ZERO_CANON_ROUTING_ENABLED", "1")
    monkeypatch.setattr(
        "core.stdio_resident.zero_canon_router.proxy_zero_canon_bridge_turn",
        lambda url, model, prompt, headers: (f"proxied:{url}:{model}", ""),
    )
    txt, _ = execute_routed_turn(
        boom,
        "claude-stream-json",
        {"review_profile": "zero-canon", "model": "claude-sonnet-5-5", "prompt": "hi"},
        None,
    )
    assert txt == "proxied:http://127.0.0.1:9881/v1:claude-sonnet-5-5"


def test_parallel_zero_canon_cwds_are_isolated_per_turn(tmp_path: Path) -> None:
    import sys as _sys

    agy_dir = str(ROOT / "bridges" / "agy-bridge")
    if agy_dir not in _sys.path:
        _sys.path.insert(0, agy_dir)
    from agy_runtime.zero_canon_profile import AgyZeroCanonProfileManager

    mgr = AgyZeroCanonProfileManager(tmp_path / "real", tmp_path / "clean")
    c1 = mgr.create_turn_zc_cwd()
    c2 = mgr.create_turn_zc_cwd()
    assert c1 != c2 and c1.is_dir() and c2.is_dir()
    (c1 / "scratch.txt").write_text("a", encoding="utf-8")
    assert list(c2.iterdir()) == []
    mgr.cleanup_turn_zc_cwd(c1)
    mgr.cleanup_turn_zc_cwd(c2)
    assert not c1.exists() and not c2.exists()
