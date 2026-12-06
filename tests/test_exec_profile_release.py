"""Синтетические release-гейты без listener, CLI и живого стенда."""

from __future__ import annotations

# pyright: reportAny=false, reportPrivateUsage=false

import io
import json
import os
import logging
from collections.abc import Callable
from dataclasses import replace
from email.message import Message
from pathlib import Path
from time import perf_counter_ns
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from adapters.stdio_resident_delta import stream_assembled_deltas
from core import exec_profile_codex_context, exec_profile_config
from core.exec_profile_config import ExecProfileConfigStore, hash_bearer_key
from core.exec_profile_host import ExecProfileService
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import ExecRequest
from core.stdio_resident import runtime_wire
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.codex_service_tier import LiveFastFlagState
from core.stdio_resident.protocol_driver import DecodedChunk
from core.zc_tools_request_policy import decide_zc_tools, read_tools_facts
from tests.test_agy_exec_barrier import (
    Profile, _block_effects, _handler, profile as profile, server as server,  # noqa: F401
)
from tests.test_exec_profile_http import Harness, _run, _wire, harness as harness  # noqa: F401
from tests.test_exec_profile_internal_wire import _policy
from tests.test_exec_profile_rollback import (
    TOKEN, OperatorConfig, _plan, operator as operator,  # noqa: F401
)


@pytest.mark.parametrize("flags", [("0", "0"), ("0", "1"), ("1", "0"), ("1", "1")])
@pytest.mark.parametrize("requested", ["Standard", "Zero-Canon", "ro", "coder", "direct-full"])
@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "claude-stream-json", "unsupported"])
def test_release_http_matrix(
    monkeypatch: pytest.MonkeyPatch, harness: Harness,
    flags: tuple[str, str], requested: str, protocol: str,
) -> None:
    enabled, agy = flags
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    monkeypatch.setenv("HUB_ZERO_CANON_ROUTING_ENABLED", "1")
    harness.host.BACKENDS.get.return_value._protocol = protocol
    explicit = requested in ("ro", "coder", "direct-full")
    headers = (("X-Exec-Profile", requested),) if explicit else ()
    if requested == "Zero-Canon":
        headers = (("X-Review-Profile", "zero-canon"),)
    body = {"model": "test", "extra_body": {"cwd": "/canonical/project"}}
    _run(harness, _wire(harness, body, headers))
    expected = 403 if explicit and enabled == "0" else 200
    if explicit and enabled == "1" and protocol == "unsupported":
        expected = 400
    if expected == 200:
        harness.handler._send.assert_not_called()
        harness.handler._reject.assert_not_called()
        target = harness.handler._serve_json if explicit else harness.handler._serve_resilient
        target.assert_called_once()
    else:
        assert harness.handler._send.call_args.args[0] == expected
        code = "exec_profile_forbidden" if expected == 403 else "exec_profile_unsupported_by_backend"
        assert harness.handler._send.call_args.args[1]["error"]["code"] == code
        harness.handler._serve_json.assert_not_called()
        harness.handler._serve_resilient.assert_not_called()
    assert harness.spawn.call_count == harness.write.call_count == 0
    assert harness.service.sessions.active_leases_snapshot() == ()


@pytest.mark.parametrize("flags", [("0", "0"), ("0", "1"), ("1", "0"), ("1", "1")])
@pytest.mark.parametrize("active", [False, True])
def test_direct_agy_release_matrix(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, str], active: bool,
) -> None:
    enabled, agy = flags
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    headers = Message()
    headers["X-Review-Profile"] = "Zero-Canon"
    reject = Mock()
    payload = {"agent_tools": active}
    plan = profile.prepare_http_turn(headers, payload, reject, tmp_path / "absent.json")
    expected = 400 if active else (200 if agy == "1" else 503)
    if expected == 200:
        assert plan is not None and plan.enabled
        assert profile.resolve_agy_mode(payload, zc_active=True) == "ask"
        reject.assert_not_called()
    else:
        assert plan is None
        code = "zero_canon_capability_forbidden" if active else "zero_canon_unsupported_by_driver"
        assert reject.call_args.args[:2] == (expected, code)


def _sse(chunks: list[DecodedChunk]) -> bytes:
    return b"".join(
        b"data: " + json.dumps(frame, separators=(",", ":")).encode() + b"\n\n"
        for frame in stream_assembled_deltas(iter(chunks), usage_enabled=False)
    )


def _assert_frozen_wire(client_tools: bool) -> None:
    codex = CodexAppServerV2Driver()
    codex._state = ProtocolState(phase=ProtocolPhase.THREAD_READY, thread_id="fixed")
    handle = Mock()
    codex._bind_handle_state(handle, codex._ctx())
    assert codex.prepare_turn(handle, {})
    handle.write.assert_not_called()
    assert codex.encode_turn("hello", {}) == (
        b'{"jsonrpc":"2.0","method":"turn/start","id":1,"params":'
        b'{"threadId":"fixed","input":[{"type":"text","text":"hello"}]}}\n'
    )
    claude = ClaudeStreamJsonDriver()
    assert claude.encode_turn("hello", {}) == (
        b'{"type": "user", "message": {"role": "user", "content": "hello"}}\n'
    )
    argv = claude.build_argv(["claude"], {"emulate_tools": client_tools})
    expected = ["claude", "--print", "--input-format", "stream-json", "--output-format", "stream-json"]
    assert argv == expected + (["--tools", ""] if client_tools else [])
    codex._state = ProtocolState(phase=ProtocolPhase.TURN_ACTIVE, thread_id="fixed", turn_id="u")
    codex_text = codex.decode_line('{"method":"item/agentMessage/delta","params":{"threadId":"fixed","turnId":"u","delta":"hello"}}')
    claude_text = claude.decode_line('{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}}')
    assert codex_text is not None and claude_text is not None
    assert _sse([codex_text, DecodedChunk(is_terminal=True)]) == _sse([claude_text, DecodedChunk(is_terminal=True)])
    assert _sse([claude_text, DecodedChunk(is_terminal=True)]) == (
        b'data: {"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    )


def _assert_frozen_mcp() -> None:
    envelope = SimpleNamespace(exec_plan=None, emulate_tools=True, tool_choice=None,
                               tool_schemas={"read": {"parameters": {"type": "object"}}})
    config = StdioPoolConfig(mcp_tool_capture_enabled=True, suppress_builtin_tools_enabled=True)
    server, session, spec = runtime_wire._build_turn_mcp_context(envelope, {"mcp_config": config})
    assert server is not None and session is not None and spec is not None
    response = session.handle_rpc_request({"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "mcp__bridge__read", "arguments": {}}})
    assert response.captured_tool_call
    chunk = runtime_wire._finish_mcp_capture(Mock(), Mock(), {}, server, cancel=False)
    assert _sse([chunk]) == (
        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
        b'"id":"call_mcp_0","type":"function","function":{"name":"read",'
        b'"arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n'
    )


@pytest.mark.parametrize("client_tools", [False, True])
def test_off_golden_no_grant_io_or_leases(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, client_tools: bool,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    for suffix in ("STRICT_MCP", "DISABLE_SLASH_COMMANDS", "DISABLE_USER_SETTINGS"):
        monkeypatch.setenv(f"BRIDGE_CLAUDE_STD_{suffix}_ENABLED", "0")
    opened = Mock(side_effect=AssertionError("OFF не открывает grant JSON"))
    acquired = Mock(side_effect=AssertionError("Standard не создаёт execution lease"))
    config_os = SimpleNamespace(**vars(os))
    config_os.open = opened
    monkeypatch.setattr(exec_profile_config, "os", config_os)
    monkeypatch.setattr(exec_profile_codex_context, "read_live_fast_flag", Mock(return_value=LiveFastFlagState()))
    monkeypatch.setattr(harness.service, "acquire_lease", acquired)
    body: dict[str, object] = {"model": "test", "messages": [{"role": "user", "content": "hello"}]}
    if client_tools:
        body["tools"] = [{"type": "function", "function": {"name": "read", "parameters": {}}}]
    context = _wire(harness, body)
    frozen_raw = cast(io.BytesIO, context.handler.rfile).getvalue()
    _run(harness, context)
    assert context.raw == frozen_raw and context.request == body
    assert harness.service.sessions.active_leases_snapshot() == ()
    harness.load.assert_not_called()
    _assert_frozen_wire(client_tools)
    if client_tools:
        _assert_frozen_mcp()
    opened.assert_not_called()
    acquired.assert_not_called()


def test_policy_lookup_p99_and_no_reparse(
    operator: OperatorConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecProfileConfigStore(trusted_parent_check=False)
    snapshot = store.load_snapshot()
    assert snapshot.valid
    loads = Mock(wraps=json.loads)
    monkeypatch.setattr(json, "loads", loads)
    template = _policy("/project")
    samples: list[int] = []
    for _ in range(200):
        stable = store.load_snapshot()
        assert stable is snapshot and stable.content_sha256 == snapshot.content_sha256
        start = perf_counter_ns()
        principal, grant = store.lookup_grant(stable, TOKEN)
        decision = resolve_exec_plan(replace(template, principal_id=principal, grant=grant,
                                             config_generation=stable.generation))
        samples.append(perf_counter_ns() - start)
        assert decision.allowed
    loads.assert_not_called()
    p99_ns = sorted(samples)[197]
    assert p99_ns <= 2_000_000, f"policy+lookup p99={p99_ns / 1_000_000:.3f} ms"
    assert operator.spawn.call_count == operator.write.call_count == 0


def test_restart_drops_leases_keeps_grants_and_g1(
    operator: OperatorConfig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    original_bytes = operator.path.read_bytes()
    old = operator.service.acquire_lease(_plan(operator.service))
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    assert not operator.service.load_snapshot().enabled and old.revoked
    restarted = ExecProfileService(ExecProfileConfigStore(trusted_parent_check=False))
    assert restarted.sessions.active_leases_snapshot() == ()
    assert not restarted.revalidate_lease(old)
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    snapshot, principal, grant = restarted.resolve_principal_grant(TOKEN)
    assert snapshot.valid and principal == "grant:operator" and grant is not None
    assert hash_bearer_key(TOKEN) in snapshot.grants
    assert operator.path.read_bytes() == original_bytes
    fresh = restarted.acquire_lease(_plan(restarted))
    assert fresh.lease_id != old.lease_id and restarted.revalidate_lease(fresh)
    denied = decide_zc_tools(True, read_tools_facts({"agent_tools": True}))
    assert not denied.allow and denied.code == "zero_canon_capability_forbidden"
    decision = resolve_exec_plan(replace(_policy("/project"),
        request=ExecRequest("coder", review_profile_zc=True)))
    assert decision.reject is not None and decision.reject.http_status == 400
    rendered = repr((snapshot, fresh, fresh.plan, decision, denied)) + caplog.text
    assert TOKEN not in rendered and hash_bearer_key(TOKEN) not in rendered
    restarted.release_lease(fresh)
    operator.service.release_lease(old)
    assert operator.spawn.call_count == operator.write.call_count == 0


@pytest.mark.parametrize("flags,active", [
    (("0", "0"), False), (("1", "0"), False),
    (("0", "0"), True), (("0", "1"), True),
    (("1", "0"), True), (("1", "1"), True),
])
def test_direct_agy_denial_has_no_effects(
    server: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, str], active: bool,
) -> None:
    enabled, agy = flags
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    spies = _block_effects(server, monkeypatch)
    monkeypatch.setattr(server, "DYNAMIC_CONFIG_PATH", tmp_path / "absent.json")
    monkeypatch.setattr(server, "_auth_ok", Mock(return_value=True))
    monkeypatch.setattr(server, "_budget", None)
    monkeypatch.setattr(server, "FLEET", {"image_limits": {"max_body_bytes": 4096}})
    handler = _handler(server, {"agent_tools": active}, None)
    post = cast(Callable[[object], None], getattr(server, "Handler").do_POST)
    post(handler)
    assert handler._reject.call_args.args[0] == (400 if active else 503)
    assert tuple(spy.call_count for spy in spies) == (0, 0, 0, 0)
    handler._serve_json.assert_not_called()
    handler._serve_sse.assert_not_called()


@pytest.mark.parametrize("flags", [("0", "0"), ("0", "1"), ("1", "0"), ("1", "1")])
def test_release_hub_g1_never_dispatches(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, str],
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", flags[0])
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", flags[1])
    context = _wire(harness, {"model": "test", "agent_tools": True},
                    (("X-Review-Profile", "zero-canon"),))
    _run(harness, context)
    assert harness.handler._reject.call_args.args[:2] == (400, "zero_canon_capability_forbidden")
    harness.handler._serve_json.assert_not_called()
    harness.handler._serve_resilient.assert_not_called()
    assert harness.spawn.call_count == harness.write.call_count == 0
