"""Tests for the resident built-in tool suppression policy (W0-C1)."""

from __future__ import annotations

import pytest

from adapters.stdio_drivers.qoder_driver import QoderAcpDriver
from core.exec_profile_types import ExecPlan
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.config import (
    FLAG_PERSISTENT_MCP_GATEWAY_ENABLED,
    StdioPoolConfig,
    persistent_mcp_gateway_enabled,
)

_SECRET = b"0123456789abcdef0123456789abcdef"
SUPPRESS_FLAG = "BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED"


def _make_envelope(
    emulate_tools: bool = False,
    exec_plan: ExecPlan | None = None,
) -> ResidentTurnEnvelope:
    return ResidentTurnEnvelope(
        identity=ResidentIdentity(
            principal_hash="p",
            conversation_id="chat",
            ephemeral=False,
            cache_key="cache",
            turn_id="turn",
            scope="scope",
            subagent_id="",
            scoped_session_id="session",
        ),
        backend_id="qoder",
        model="qoder-model",
        effort="low",
        cwd_norm="/tmp",
        secret=_SECRET,
        emulate_tools=emulate_tools,
        exec_plan=exec_plan,
    )


def _force_suppress_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "core.resident_turn_envelope.suppress_builtin_tools_enabled",
        lambda: True,
    )
    monkeypatch.setenv(SUPPRESS_FLAG, "1")


def test_persistent_mcp_gateway_default_is_false() -> None:
    assert persistent_mcp_gateway_enabled(environ={}) is False
    config = StdioPoolConfig()
    assert config.persistent_mcp_gateway_enabled is False
    assert config.suppress_builtin_tools_enabled is False


def test_persistent_mcp_gateway_enabled_via_environ() -> None:
    assert persistent_mcp_gateway_enabled(
        environ={FLAG_PERSISTENT_MCP_GATEWAY_ENABLED: "1"},
    ) is True
    assert persistent_mcp_gateway_enabled(
        environ={FLAG_PERSISTENT_MCP_GATEWAY_ENABLED: "0"},
    ) is False


def test_stdio_pool_config_from_env_persistent_mcp_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_PERSISTENT_MCP_GATEWAY_ENABLED, "1")
    assert StdioPoolConfig.from_env().persistent_mcp_gateway_enabled is True
    assert StdioPoolConfig.from_env({}).persistent_mcp_gateway_enabled is False


def test_envelope_suppresses_tools_with_flag_on_emulate_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_suppress_on(monkeypatch)
    envelope = _make_envelope(emulate_tools=False)
    assert envelope.slot_profile == "tools-suppressed"
    options = QoderAcpDriver().build_turn_options({}, envelope)
    assert options.get("suppress_builtin_tools") is True
    argv = QoderAcpDriver().build_argv(["/opt/homebrew/bin/qodercli"], options)
    assert "--tools" in argv
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv
    claude_options = ClaudeStreamJsonDriver().build_turn_options({}, envelope)
    assert claude_options.get("suppress_builtin_tools") is True


def test_envelope_suppresses_tools_with_flag_on_emulate_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_suppress_on(monkeypatch)
    envelope = _make_envelope(emulate_tools=True)
    assert envelope.slot_profile == "tools-suppressed"


def test_explicit_suppress_builtin_tools_false_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_suppress_on(monkeypatch)
    envelope = _make_envelope(emulate_tools=False)
    base_options = {"suppress_builtin_tools": False}
    qoder_options = QoderAcpDriver().build_turn_options(base_options, envelope)
    assert qoder_options.get("suppress_builtin_tools") is False
    claude_options = ClaudeStreamJsonDriver().build_turn_options(
        base_options, envelope
    )
    assert claude_options.get("suppress_builtin_tools") is False


def test_server_exec_plan_keeps_exec_slot_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_suppress_on(monkeypatch)
    exec_plan = ExecPlan(
        requested_profile="ro",
        effective_profile="server:default",
        execution_mode="server",
        canonical_cwd="/tmp",
        capabilities=None,
        authorization_scope="principal:test",
        grant_id=None,
        config_generation=1,
    )
    envelope = _make_envelope(exec_plan=exec_plan)
    assert envelope.slot_profile.startswith("exec:")
    assert "tools-suppressed" not in envelope.slot_profile


def test_flag_off_keeps_legacy_slot_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "core.resident_turn_envelope.suppress_builtin_tools_enabled",
        lambda: False,
    )
    monkeypatch.setenv(SUPPRESS_FLAG, "0")
    assert _make_envelope(emulate_tools=False).slot_profile == "default"
    assert _make_envelope(emulate_tools=True).slot_profile == "emulate-unsuppressed"
