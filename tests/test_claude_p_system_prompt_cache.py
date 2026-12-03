"""AC-1..AC-3: вынос длинного system-префикса в `--append-system-prompt-file` (claude-p-bridge)."""

from __future__ import annotations

import copy
import http.client
import importlib.util
import json
import stat
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import claude_system_prompt as csp  # noqa: E402
from core.claude_session import assert_zero_canon_argv_safe  # noqa: E402

SECRET = "TOPSECRET-SYSTEM-PROMPT-MARKER"
LONG = SECRET + " " + "x" * 6100
FLAG = "--append-system-prompt-file"


@pytest.fixture(autouse=True)
def cfg_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    monkeypatch.delenv(csp.APPEND_SYSTEM_PROMPT_FLAG, raising=False)
    monkeypatch.delenv(csp.APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY, raising=False)
    return path


def _msg(role: str, content: Any) -> dict[str, Any]:
    return {"role": role, "content": content}


# ---------------------------------------------------------------- extract / split


def test_extract_contiguous_system_and_developer_prefix() -> None:
    msgs = [_msg("system", "A"), _msg("developer", "B"), _msg("user", "hi"), _msg("system", "late")]
    out = csp.extract_leading_system_prompt(msgs)
    assert out.system_text == "A\n\nB" and out.extracted_count == 2
    assert out.remaining_messages == msgs[2:]  # поздний system остаётся на месте


def test_extract_does_not_mutate_input() -> None:
    msgs = [_msg("system", [{"type": "text", "text": "A\x00"}]), _msg("user", "hi")]
    snapshot = copy.deepcopy(msgs)
    out = csp.extract_leading_system_prompt(msgs)
    assert msgs == snapshot and out.remaining_messages is not msgs
    split = csp.prepare_system_prompt_split(msgs, min_chars=0)
    assert msgs == snapshot and split.messages is not msgs


@pytest.mark.parametrize(
    "bad",
    [
        _msg("system", "[context pruned]"),
        _msg("system", [{"type": "text", "text": "t"}, {"type": "image_url", "image_url": {"url": "data:x"}}]),
        _msg("developer", [{"type": "image", "source": {}}]),
    ],
)
def test_extract_stops_on_prune_marker_or_non_text_block(bad: dict[str, Any]) -> None:
    msgs = [_msg("system", "keep"), bad, _msg("system", "after"), _msg("user", "q")]
    out = csp.extract_leading_system_prompt(msgs)
    assert out.system_text == "keep" and out.extracted_count == 1
    assert out.remaining_messages == msgs[1:]


def test_system_only_request_is_not_split() -> None:
    msgs = [_msg("system", LONG), _msg("developer", "d")]
    split = csp.prepare_system_prompt_split(msgs, min_chars=0)
    assert split == csp.SystemPromptSplit(False, None, msgs)
    from core.tool_emulation import _messages_to_prompt

    assert "PONG" not in _messages_to_prompt(split.messages)


def test_threshold_boundary_and_override() -> None:
    user = _msg("user", "q")
    below = csp.prepare_system_prompt_split([_msg("system", "a" * 5999), user])
    at = csp.prepare_system_prompt_split([_msg("system", "a" * 6000), user])
    assert not below.active and at.active and at.messages == [user]
    assert csp.prepare_system_prompt_split([_msg("system", "a" * 10), user], min_chars=10).active
    assert csp.prepare_system_prompt_split([_msg("system", "a"), user], min_chars=-5).active  # < 0 -> 0
    assert not csp.prepare_system_prompt_split([_msg("system", ""), user], min_chars=0).active


def test_resume_and_kill_switch_disable_split(cfg_path: Path) -> None:
    msgs = [_msg("system", LONG), _msg("user", "q")]
    assert csp.prepare_system_prompt_split(msgs).active
    assert not csp.prepare_system_prompt_split(msgs, is_resume=True).active
    assert not csp.prepare_system_prompt_split(msgs, enabled=False).active
    cfg_path.write_text(json.dumps({csp.APPEND_SYSTEM_PROMPT_FLAG: False}))
    assert not csp.prepare_system_prompt_split(msgs).active


def test_split_api_has_no_tools_inputs_so_tool_schemas_never_count() -> None:
    import inspect

    params = inspect.signature(csp.prepare_system_prompt_split).parameters
    assert not {"tools", "tool_choice"} & set(params)
    assert not csp.prepare_system_prompt_split([_msg("system", "short"), _msg("user", "q")], min_chars=100).active


def test_min_chars_priority_dynamic_config_over_env_over_default(
    cfg_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = csp.APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY
    assert csp.resolve_min_system_prompt_chars() == 6000
    monkeypatch.setenv(key, "123")
    assert csp.resolve_min_system_prompt_chars() == 123
    cfg_path.write_text(json.dumps({key: 77}))
    assert csp.resolve_min_system_prompt_chars() == 77  # конфиг > env
    cfg_path.write_text(json.dumps({key: -4}))
    assert csp.resolve_min_system_prompt_chars() == 0
    cfg_path.write_text(json.dumps({"other": 1}))
    assert csp.resolve_min_system_prompt_chars() == 123  # ключа нет -> env
    monkeypatch.setenv(key, "abc")
    assert csp.resolve_min_system_prompt_chars() == 6000
    assert csp.resolve_min_system_prompt_chars(default=42) == 42


@pytest.mark.parametrize("bad", [True, 1.5, "10", None, [1]])
def test_min_chars_rejects_non_int_including_bool(cfg_path: Path, monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    monkeypatch.setenv(csp.APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY, "5")
    cfg_path.write_text(json.dumps({csp.APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY: bad}))
    assert csp.resolve_min_system_prompt_chars() == 6000  # true != 1; невалидное -> default
    cfg_path.write_text("{broken")
    assert csp.resolve_min_system_prompt_chars() == 6000


def test_kill_switch_priority_dynamic_config_over_env_over_default(
    cfg_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = csp.APPEND_SYSTEM_PROMPT_FLAG
    assert csp.is_append_system_prompt_file_enabled() is True
    monkeypatch.setenv(flag, "0")
    assert csp.is_append_system_prompt_file_enabled() is False
    cfg_path.write_text(json.dumps({flag: True}))
    assert csp.is_append_system_prompt_file_enabled() is True  # конфиг > env
    assert csp.default_dynamic_config_path() == cfg_path


# ---------------------------------------------------------------- staging / security


def test_stage_permissions_nul_strip_and_cleanup(tmp_path: Path) -> None:
    staged = csp.stage_system_prompt_file("a\x00b" + "é", base_dir=tmp_path)
    assert staged.file_path.name == csp.SYSTEM_PROMPT_FILENAME
    assert stat.S_IMODE(staged.dir_path.stat().st_mode) == 0o700
    assert stat.S_IMODE(staged.file_path.stat().st_mode) == 0o600
    assert staged.file_path.read_bytes() == "abé".encode() and staged.byte_len == 4
    csp.cleanup_system_prompt_dir(staged)
    csp.cleanup_system_prompt_dir(staged)  # идемпотентно
    csp.cleanup_system_prompt_dir(None)
    assert not staged.dir_path.exists()


def test_stage_cleans_dir_on_base_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(fd: int, mode: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(csp.os, "fchmod", boom)
    with pytest.raises(KeyboardInterrupt):
        csp.stage_system_prompt_file("x", base_dir=tmp_path)
    assert list(tmp_path.glob("claude-sysprompt-*")) == []


def test_zero_canon_guard_accepts_append_system_prompt_file(tmp_path: Path) -> None:
    argv = ["claude", "-p", "--no-session-persistence", FLAG, str(tmp_path / "system_prompt.txt")]
    assert_zero_canon_argv_safe(argv, zero_canon=True)


# ---------------------------------------------------------------- bridge integration

FAKE_CLAUDE = """#!{python}
import json, os, sys
stdin = sys.stdin.read()
argv = sys.argv[1:]
sysfile = None
if "{flag}" in argv:
    path = argv[argv.index("{flag}") + 1]
    st = os.stat(path)
    sysfile = {{"path": path, "text": open(path).read(), "mode": st.st_mode & 0o777,
               "dir_mode": os.stat(os.path.dirname(path)).st_mode & 0o777}}
json.dump({{"argv": argv, "stdin": stdin, "sysfile": sysfile}}, open(os.environ["FAKE_OUT"], "w"))
print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta",
      "delta": {{"type": "text_delta", "text": "ok"}}}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "result": "ok",
      "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
"""


class Env:
    def __init__(self, bridge: ModuleType, port: int, out: Path, tmp: Path) -> None:
        self.bridge, self.port, self.out, self.tmp = bridge, port, out, tmp
        self.spawn_calls: list[list[str]] = []
        self.acquire_calls = 0
        self.logs: list[str] = []

    def post(self, messages: list[dict[str, Any]], **extra: Any) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            body = json.dumps({"model": "claude-haiku-5-5", "messages": messages, "stream": False, **extra})
            conn.request("POST", "/v1/chat/completions", body=body,
                         headers={"Content-Type": "application/json", "Authorization": "Bearer test-key"})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read() or b"{}")
        finally:
            conn.close()

    def captured(self) -> dict[str, Any]:
        return json.loads(self.out.read_text())


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Env]:
    spec = importlib.util.spec_from_file_location("claude_p_bridge_sysprompt", ROOT / "bridges" / "claude-p-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    fake = tmp_path / "fake-claude"
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable, flag=FLAG))
    fake.chmod(0o755)
    out = tmp_path / "out.json"
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    monkeypatch.setenv("FAKE_OUT", str(out))
    monkeypatch.setenv("TMPDIR", str(tmpdir))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.setattr(bridge, "AUTH_KEY", "test-key")
    monkeypatch.setattr(bridge, "CLAUDE_BIN", str(fake))
    monkeypatch.setattr(bridge, "WORKSPACE", tmp_path / "ws")
    monkeypatch.setattr(bridge, "_prepare_claude_home", lambda *a, **k: tmp_path / "home")
    server = bridge.Server(("127.0.0.1", 0), bridge.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state = Env(bridge, server.server_address[1], out, tmpdir)

    real_spawn, real_acquire = bridge.spawn_registered, bridge.acquire_claude_run_proc

    def spawn(cmd: list[str], **kw: Any) -> Any:
        state.spawn_calls.append(list(cmd))
        return real_spawn(cmd, **kw)

    for attr in ("unregister", "set_blocked"):
        setattr(spawn, attr, getattr(real_spawn, attr))

    def acquire(req: Any, cold: Any) -> Any:
        state.acquire_calls += 1
        return real_acquire(req, cold)

    monkeypatch.setattr(bridge, "spawn_registered", spawn)
    monkeypatch.setattr(bridge, "acquire_claude_run_proc", acquire)
    monkeypatch.setattr(bridge, "_log", state.logs.append)
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_long_system_goes_to_file_with_cold_spawn(env: Env) -> None:
    status, body = env.post([_msg("system", LONG), _msg("user", "question?")])
    assert status == 200 and body["choices"][0]["message"]["content"] == "ok"
    cap = env.captured()
    argv = cap["argv"]
    assert argv[argv.index(FLAG) + 1] == cap["sysfile"]["path"]
    assert cap["sysfile"]["text"] == LONG
    assert (cap["sysfile"]["mode"], cap["sysfile"]["dir_mode"]) == (0o600, 0o700)
    assert SECRET not in cap["stdin"] and "[system]" not in cap["stdin"] and "question?" in cap["stdin"]
    assert len(env.spawn_calls) == 1 and env.acquire_calls == 0  # холодный spawn мимо пула
    assert not Path(cap["sysfile"]["path"]).parent.exists()  # каталог удалён после хода
    assert list(env.tmp.glob("claude-sysprompt-*")) == []
    blob = "\n".join(env.logs) + "\n".join(" ".join(c) for c in env.spawn_calls)
    assert SECRET not in blob and "sysprompt_file=1" in blob and "sysprompt_bytes=" in blob
    assert_zero_canon_argv_safe(env.spawn_calls[0], zero_canon=True)


def test_short_system_keeps_standby_path(env: Env) -> None:
    status, _ = env.post([_msg("system", "be brief"), _msg("user", "question?")])
    assert status == 200
    cap = env.captured()
    assert FLAG not in cap["argv"] and cap["sysfile"] is None
    assert "be brief" in cap["stdin"]
    assert env.acquire_calls == 1


def test_system_only_request_keeps_system_in_stdin(env: Env) -> None:
    status, _ = env.post([_msg("system", LONG)])
    assert status == 200
    cap = env.captured()
    assert FLAG not in cap["argv"] and SECRET in cap["stdin"] and "PONG" not in cap["stdin"]
    assert env.acquire_calls == 1


def test_kill_switch_runtime_returns_stdin_path(env: Env, cfg_path: Path) -> None:
    cfg_path.write_text(json.dumps({csp.APPEND_SYSTEM_PROMPT_FLAG: False}))
    status, _ = env.post([_msg("system", LONG), _msg("user", "q")])
    assert status == 200
    cap = env.captured()
    assert FLAG not in cap["argv"] and SECRET in cap["stdin"] and env.acquire_calls == 1


def test_tools_and_tool_choice_stay_in_stdin(env: Env) -> None:
    tools = [{"type": "function", "function": {"name": "get_weather", "description": "d", "parameters": {"type": "object"}}}]
    status, _ = env.post([_msg("system", LONG), _msg("user", "q")], tools=tools, tool_choice="auto")
    assert status == 200
    cap = env.captured()
    assert FLAG in cap["argv"] and "get_weather" in cap["stdin"] and SECRET not in cap["stdin"]
    assert "get_weather" not in cap["sysfile"]["text"]


def test_resume_session_keeps_system_in_stdin(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.claude_session import SessionMode, SessionPlan

    turn = env.bridge._Turn("FULL-PROMPT", "claude-haiku-5-5", "low", "t", [], [],
                            env.bridge.build_mode_spec(env.bridge.resolve_tool_mode([], None), None),
                            None, SessionPlan(SessionMode.RESUME, "sid"), (LONG, "REDUCED"))
    seen: list[tuple[str, dict[str, Any]]] = []

    class StopRun(Exception):
        pass

    def fake_run(prompt: str, *a: Any, **kw: Any) -> Any:
        seen.append((prompt, kw))
        raise StopRun

    monkeypatch.setattr(env.bridge, "Run", fake_run)
    handler = object.__new__(env.bridge.Handler)
    with pytest.raises(StopRun):
        handler._run_staged(turn, None)  # type: ignore[arg-type]
    assert seen[0][0] == "FULL-PROMPT" and "staged_sys" not in seen[0][1]
    assert list(env.tmp.glob("claude-sysprompt-*")) == []


def test_staging_dir_cleaned_when_run_init_fails(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*a: Any, **kw: Any) -> Any:
        assert kw["staged_sys"].dir_path.exists()
        raise OSError("spawn failed")

    monkeypatch.setattr(env.bridge, "Run", failing)
    status, body = env.post([_msg("system", LONG), _msg("user", "q")])
    assert status != 200 or "error" in json.dumps(body)
    assert list(env.tmp.glob("claude-sysprompt-*")) == []


def test_run_close_removes_staged_dir(env: Env, tmp_path: Path) -> None:
    staged = csp.stage_system_prompt_file(LONG, base_dir=env.tmp)
    run = env.bridge.Run("prompt", "claude-haiku-5-5", "low", "t", staged_sys=staged)
    assert FLAG in run.cmd and staged.dir_path.exists()
    run.close()
    assert not staged.dir_path.exists()
    assert env.acquire_calls == 0 and len(env.spawn_calls) == 1


def test_server_loc_budget() -> None:
    assert len((ROOT / "bridges/claude-p-bridge/server.py").read_text().splitlines()) <= 1005
