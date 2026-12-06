"""Проверки настоящего CLI wire без запуска внешних процессов."""

from __future__ import annotations

# pyright: reportAny=false, reportPrivateUsage=false

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_types import ExecPlan
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import (
    EffectKind, EventKind, ProtocolEvent, ProtocolPhase, ProtocolState, transition,
)


def _plan(profile: str, protocol: str = "codex-app-server-v2") -> ExecPlan:
    return ExecPlan(
        profile, profile, "server", "/canonical/project",
        lookup_backend_capabilities("stdio_resident", protocol), "scope", "grant", 1,
    )


def _prepare(driver: CodexAppServerV2Driver, monkeypatch: pytest.MonkeyPatch) -> Mock:
    driver._state = ProtocolState(phase=ProtocolPhase.THREAD_READY, thread_id="old")
    handle = Mock()
    driver._bind_handle_state(handle, driver._ctx())

    def acknowledge(*_: object) -> bool:
        state, effects = transition(driver.protocol_state, ProtocolEvent(
            EventKind.SERVER_FRAME,
            {"id": driver.protocol_state.pending_request_id, "result": {"thread": {"id": "new"}}},
        ))
        assert not effects
        driver._state = state
        return state.phase is ProtocolPhase.THREAD_READY

    monkeypatch.setattr(driver, "_await_phase", acknowledge)
    return handle


@pytest.mark.parametrize("profile,sandbox,policy", [
    ("ro", "read-only", {"type": "readOnly", "networkAccess": False}),
    ("coder", "workspace-write", {"type": "workspaceWrite", "writableRoots": ["/canonical/project"], "networkAccess": False}),
    ("direct-full", "danger-full-access", {"type": "dangerFullAccess"}),
])
def test_codex_real_thread_and_turn_frames(
    monkeypatch: pytest.MonkeyPatch, profile: str, sandbox: str, policy: dict[str, object],
) -> None:
    driver = CodexAppServerV2Driver()
    handle = _prepare(driver, monkeypatch)
    context = {"exec_plan": _plan(profile), "cwd": "/untrusted", "suppress_tools": True}
    assert driver.prepare_turn(handle, context)
    handle.write.assert_called_once()
    thread = json.loads(handle.write.call_args.args[0])
    assert thread["method"] == "thread/start"
    assert thread["params"]["sandbox"] == sandbox
    assert thread["params"]["approvalPolicy"] == "never"
    assert thread["params"]["cwd"] == "/canonical/project"
    turn = json.loads(driver.encode_turn("hello", context))
    assert turn["method"] == "turn/start"
    assert turn["params"]["threadId"] == "new"
    assert turn["params"]["sandboxPolicy"] == policy
    assert turn["params"]["approvalPolicy"] == "never"
    assert "exec_plan" not in thread["params"] and "exec_plan" not in turn["params"]


def test_standard_warm_path_and_frozen_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    driver = CodexAppServerV2Driver()
    handle = _prepare(driver, monkeypatch)
    assert driver.prepare_turn(handle, {})
    handle.write.assert_not_called()
    assert driver.encode_turn("hello", {}) == (
        b'{"jsonrpc":"2.0","method":"turn/start","id":1,"params":'
        b'{"threadId":"old","input":[{"type":"text","text":"hello"}]}}\n'
    )
    driver._state = ProtocolState(phase=ProtocolPhase.INITIALIZED)
    assert driver.prepare_turn(handle, {})
    assert handle.write.call_args.args[0] == (
        b'{"jsonrpc":"2.0","method":"thread/start","id":1,"params":{"ephemeral":true}}\n'
    )


@pytest.mark.parametrize("method", [
    "item/commandExecution/outputDelta", "item/fileChange/patchUpdated", "item/started",
])
@pytest.mark.parametrize("mode", ["server", "suppressed", "zero-canon"])
def test_codex_native_events_are_internal_or_fail_closed(method: str, mode: str) -> None:
    driver = CodexAppServerV2Driver()
    driver._state = ProtocolState(
        phase=ProtocolPhase.TURN_ACTIVE, thread_id="thread", turn_id="turn",
        suppress_tools=True, zero_canon=mode == "zero-canon",
        exec_plan=_plan("coder") if mode == "server" else None,
    )
    chunk = driver.decode_line(json.dumps({"method": method, "params": {
        "threadId": "thread", "turnId": "turn", "delta": "SECRET-OUTPUT",
        "item": {"type": "commandExecution", "command": "SECRET-COMMAND"},
    }}))
    assert chunk is not None
    if mode == "server":
        assert chunk.reasoning and not chunk.text and not chunk.tool_calls
        assert not chunk.is_tool_stop and not chunk.is_terminal
        assert "SECRET" not in chunk.reasoning
        assert driver.protocol_state.error_code is None
    else:
        expected = "zero_canon_tool_event_forbidden" if mode == "zero-canon" else "builtin_tool_event_forbidden"
        assert driver.protocol_state.error_code == expected
        assert driver.protocol_state.phase is ProtocolPhase.FAILED


@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
def test_claude_real_options_and_argv(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    driver = ClaudeStreamJsonDriver()
    plan = _plan(profile, "claude-stream-json")
    envelope = SimpleNamespace(exec_plan=plan, emulate_tools=True, review_profile="standard")
    options = driver.build_turn_options({"emulate_tools": True}, envelope)
    assert options["exec_plan"] is plan and options["suppress_builtin_tools"] is False
    argv = driver.build_argv(["claude"], {**options, "exec_lease": object()})
    assert "--exec-plan" not in argv and "--exec-lease" not in argv
    assert argv.count("--permission-mode") == 1
    if profile == "ro":
        assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert {"--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"} <= set(argv)
        assert not {"Bash", "Write", "Edit"}.intersection(argv)
    else:
        assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
        assert "--tools" not in argv


@pytest.mark.parametrize("flag", [
    "--tools", "--permission-mode", "--add-dir", "--mcp-config", "--plugin-dir", "-c", "-r",
])
@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
def test_claude_conflicting_base_argv_rejected(flag: str, profile: str) -> None:
    with pytest.raises(ValueError, match="conflicting_claude_exec_flags"):
        _ = ClaudeStreamJsonDriver().build_argv(["claude", flag, "override"], {
            "exec_plan": _plan(profile, "claude-stream-json"),
        })


@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
def test_claude_native_cycle_and_standard_decode(profile: str) -> None:
    driver = ClaudeStreamJsonDriver()
    raw = json.dumps({"type": "stream_event", "event": {
        "type": "content_block_start", "content_block": {
            "type": "tool_use", "id": "call", "name": "Bash", "input": {"command": "SECRET"},
        },
    }})
    standard = driver.decode_line(raw)
    assert standard is not None and standard.tool_calls and standard.is_tool_stop
    assert driver.prepare_turn(None, {"exec_plan": _plan(profile, "claude-stream-json")})
    native = driver.decode_line(raw)
    assert native is not None and native.reasoning and not native.tool_calls
    assert not native.is_tool_stop and not driver.is_tool_stop(raw, native)
    assert not native.is_terminal and not native.text and "SECRET" not in native.reasoning
    final = driver.decode_line('{"type":"result","result":"done"}')
    assert final is not None and final.is_terminal and final.text == "done"
    assert driver.perform_turn_teardown(None, {})
    assert driver.decode_line(raw) == standard


def test_codex_transition_keeps_plan_across_ack() -> None:
    plan = _plan("coder")
    state, effects = transition(ProtocolState(phase=ProtocolPhase.INITIALIZED), ProtocolEvent(
        EventKind.START_THREAD, {"exec_plan": plan},
    ))
    assert effects[0].kind is EffectKind.SEND_FRAME
    ready = replace(state, phase=ProtocolPhase.THREAD_READY, thread_id="thread")
    active, effects = transition(ready, ProtocolEvent(EventKind.START_TURN, {"prompt": "hello"}))
    assert active.exec_plan is plan
    assert effects[0].payload["method"] == "turn/start"


def test_claude_standard_off_frozen_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    for flag in ("STRICT_MCP", "DISABLE_SLASH_COMMANDS", "DISABLE_USER_SETTINGS"):
        monkeypatch.setenv(f"BRIDGE_CLAUDE_STD_{flag}_ENABLED", "0")
    driver = ClaudeStreamJsonDriver()
    assert driver.build_argv(["claude"], {"emulate_tools": True}) == [
        "claude", "--print", "--input-format", "stream-json",
        "--output-format", "stream-json", "--tools", "",
    ]
