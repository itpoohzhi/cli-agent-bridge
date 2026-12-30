"""Контракты opt-in проводки MCP-шлюза в Codex ``thread/start`` (без сокетов и процессов)."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast

import pytest

from core import exec_profile_codex_context as ctx_mod
from core.stdio_resident import codex_mcp_wire as wire
from core.stdio_resident.codex_tool_suppression import SUPPRESSION_SLIM_CONFIG
from core.stdio_resident.mcp_capture_server import TurnWireSessionScope

if TYPE_CHECKING:
    from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec

FLAG: Final[str] = wire.NATIVE_MCP_ENABLED_ENV
URL: Final[str] = "http://127.0.0.1:1/mcp"
TOKEN: Final[str] = "tok-secret-w6"
TOOLS: Final[frozenset[str]] = frozenset({"read_file", "grep"})
SERVER_PLAN: Final[object] = object()
EXPECTED_SERVERS: Final[dict[str, object]] = {
    "bridge": {
        "url": URL,
        "http_headers": {"Authorization": f"Bearer {TOKEN}"},
        "enabled_tools": sorted(TOOLS),
        "tools": {name: {"approval_mode": "approve"} for name in TOOLS},
    }
}
_REAL_READ_FLAG = wire.read_native_mcp_flag


def _spec(**overrides: object) -> TurnMcpSessionSpec:
    fields: dict[str, object] = {
        "mcp_url": URL,
        "bearer_token": TOKEN,
        "server_name": "bridge",
        "emulate_tools": True,
        "gateway_kind": "persistent",
        "gateway_epoch": 1,
        "tool_schemas_digest": "a" * 64,
        "allowed_tool_names": TOOLS,
    }
    fields.update(overrides)
    return cast("TurnMcpSessionSpec", cast(object, SimpleNamespace(**fields)))


def _scope(**overrides: object) -> TurnWireSessionScope:
    return cast(TurnWireSessionScope, cast(object, SimpleNamespace(spec=_spec(**overrides))))


def _run_thread_event(
    monkeypatch: pytest.MonkeyPatch, *, flag: str | None, zc: bool = False, plan: object = None
) -> dict[str, object]:
    """Прогнать `_thread_event_and_policy` с активным scope и вернуть params события."""
    captured: list[dict[str, object]] = []

    def fake_event(_kind: object, params: dict[str, object], **_kw: object) -> object:
        captured.append(params)
        return SimpleNamespace(params=params)

    def hermetic_flag(env: Mapping[str, str] | None = None) -> bool:
        return _REAL_READ_FLAG(env, dynamic_config_reader=lambda: {})

    active = _scope()
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(TurnWireSessionScope, "current", staticmethod(lambda: active))
    monkeypatch.setattr(wire, "read_native_mcp_flag", hermetic_flag)
    monkeypatch.setattr(ctx_mod, "ProtocolEvent", fake_event)
    monkeypatch.setattr(ctx_mod, "build_thread_params", lambda _ctx, _zc: {"model": "gpt-test"})
    monkeypatch.setattr(ctx_mod, "is_server_exec_plan", lambda p: p is SERVER_PLAN)
    # Подавление включено всегда: zc/server_exec обязана отсечь сама ветка.
    monkeypatch.setattr(ctx_mod, "_desired_suppress_tools", lambda _ctx, _zc: True)
    monkeypatch.setattr(
        ctx_mod, "_resolve_suppression_bundle", lambda *_a, **_kw: (False, "base", "dev", "fp", False)
    )
    env = {} if flag is None else {FLAG: flag}
    _ = ctx_mod._thread_event_and_policy({"env": env, "exec_plan": plan, "model": "gpt-test"}, zc, False)
    assert len(captured) == 1
    return captured[0]


def _without_mcp(cfg: object) -> dict[str, object]:
    assert isinstance(cfg, Mapping)
    return {k: v for k, v in cast(Mapping[str, object], cfg).items() if k != "mcp_servers"}


@pytest.mark.parametrize(
    ("dynamic", "env", "expected"),
    [
        ({FLAG: True}, {FLAG: "false"}, True),
        ({FLAG: False}, {FLAG: "true"}, False),
        ({}, {FLAG: "true"}, True),
        ({}, {FLAG: "false"}, False),
        ({}, {}, False),
    ],
)
def test_flag_priority(
    monkeypatch: pytest.MonkeyPatch, dynamic: dict[str, object], env: dict[str, str], expected: bool
) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    assert wire.read_native_mcp_flag(env, dynamic_config_reader=lambda: dynamic) is expected


@pytest.mark.parametrize(
    "error", [RuntimeError("snapshot"), OSError("io"), json.JSONDecodeError("broken", "{", 1)]
)
def test_flag_fail_closed_on_reader_error(error: Exception) -> None:
    def broken() -> Mapping[str, object] | None:
        raise error

    assert wire.read_native_mcp_flag({FLAG: "true"}, dynamic_config_reader=broken) is False


def test_flag_fail_closed_on_resolver_error_or_non_bool(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_kw: object) -> tuple[bool, str]:
        raise RuntimeError("ConfigSnapshotError")

    monkeypatch.setattr(wire, "resolve_live_flag_state", boom)
    assert wire.read_native_mcp_flag({FLAG: "true"}) is False
    monkeypatch.setattr(wire, "resolve_live_flag_state", lambda *_a, **_kw: ("true", "env"))
    assert wire.read_native_mcp_flag({FLAG: "true"}) is False


@pytest.mark.parametrize("flag", [None, "false"])
def test_default_false_keeps_thread_params_untouched(monkeypatch: pytest.MonkeyPatch, flag: str | None) -> None:
    params = _run_thread_event(monkeypatch, flag=flag)
    assert params["config"] is params["suppression_config"]
    assert TOKEN not in repr(params)


def test_enabled_adds_bridge_and_keeps_suppression(monkeypatch: pytest.MonkeyPatch) -> None:
    slim_before = repr(SUPPRESSION_SLIM_CONFIG)
    params = _run_thread_event(monkeypatch, flag="true")
    config = cast(dict[str, object], params["config"])
    assert config["mcp_servers"] == EXPECTED_SERVERS
    assert _without_mcp(config) == _without_mcp(params["suppression_config"])
    assert _without_mcp(config)
    assert TOKEN not in repr(params["suppression_config"])
    assert repr(SUPPRESSION_SLIM_CONFIG) == slim_before


@pytest.mark.parametrize(("zc", "plan"), [(True, None), (False, SERVER_PLAN)])
def test_zero_canon_and_server_exec_never_get_mcp(
    monkeypatch: pytest.MonkeyPatch, zc: bool, plan: object
) -> None:
    params = _run_thread_event(monkeypatch, flag="true", zc=zc, plan=plan)
    assert TOKEN not in repr(params)
    assert URL not in repr(params)


def test_attach_without_scope_or_with_bad_spec_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wire, "read_native_mcp_flag", lambda _env=None: True)
    monkeypatch.setattr(TurnWireSessionScope, "current", staticmethod(lambda: None))
    config: dict[str, object] = {"web_search": "disabled"}
    params: dict[str, object] = {"config": config}
    assert wire.attach_codex_mcp_config(params) is False
    assert wire.attach_codex_mcp_config(params, scope=_scope(gateway_kind="none")) is False
    assert params == {"config": {"web_search": "disabled"}}
    assert params["config"] is config

    assert wire.attach_codex_mcp_config(params, scope=_scope()) is True
    assert config == {"web_search": "disabled"}
    assert params["config"] == {"web_search": "disabled", "mcp_servers": EXPECTED_SERVERS}


@pytest.mark.parametrize("kind", ["persistent", "ephemeral"])
def test_build_config_accepts_live_gateways(kind: str) -> None:
    assert wire.build_codex_mcp_server_config(_spec(gateway_kind=kind)) == EXPECTED_SERVERS


def test_build_config_rejects_empty_allowlist() -> None:
    assert wire.build_codex_mcp_server_config(_spec(allowed_tool_names=frozenset())) is None


@pytest.mark.parametrize("name", ["*", "grep*", "", " \t"])
def test_build_config_rejects_blank_or_wildcard_tool_names(name: str) -> None:
    assert wire.build_codex_mcp_server_config(_spec(allowed_tool_names=frozenset({"grep", name}))) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/mcp",
        "http://evil.example/mcp",
        "https://localhost/mcp",
        "http://127.0.0.1:not-a-port/mcp",
        "http://127.0.0.1:99999/mcp",
    ],
)
def test_build_config_requires_loopback_http(url: str) -> None:
    assert wire.build_codex_mcp_server_config(_spec(mcp_url=url)) is None


@pytest.mark.parametrize(
    "overrides",
    [{"gateway_kind": "none"}, {"bearer_token": ""}, {"mcp_url": ""}, {"server_name": ""}, {"emulate_tools": False}],
)
def test_build_config_rejects_incomplete_spec(overrides: dict[str, object]) -> None:
    assert wire.build_codex_mcp_server_config(_spec(**overrides)) is None


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"type": "mcpToolCall", "server": "bridge", "tool": "grep"}, True),
        ({"type": "mcpToolCall", "server": "other", "tool": "grep"}, False),
        ({"type": "mcpToolCall", "server": "bridge", "tool": "rm"}, False),
        ({"type": "mcpToolCall", "server": "bridge", "tool": ["grep"]}, False),
        ({"type": "mcpToolCall", "server": "bridge"}, False),
        ({"type": "commandExecution", "server": "bridge", "tool": "grep"}, False),
        ({"type": "fileChange", "server": "bridge", "tool": "grep"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_mcp_item_allowlist(item: dict[str, object] | None, expected: bool) -> None:
    assert wire.is_allowed_bridge_mcp_item(item, allowed_server="bridge", allowed_tools=TOOLS) is expected


def test_mcp_item_empty_allowed_server_is_rejected() -> None:
    item = {"type": "mcpToolCall", "server": "", "tool": "grep"}
    assert wire.is_allowed_bridge_mcp_item(item, allowed_server="", allowed_tools=TOOLS) is False


def test_elicitation_is_forbidden() -> None:
    assert wire.is_forbidden_elicitation_method("mcpServer/elicitation/request") is True
    assert wire.is_forbidden_elicitation_method("  MCPSERVER/Elicitation/Request ") is True
    assert wire.is_forbidden_elicitation_method("item/started") is False
    assert wire.is_forbidden_elicitation_method(None) is False


def test_turn_notification_blocks_elicitation() -> None:
    from core.stdio_resident import codex_protocol_fsm as fsm

    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        thread_id="thread-1",
        turn_id="turn-1",
        suppress_tools=True,
        zero_canon=False,
    )
    method = "mcpServer/elicitation/request"
    next_state, effects = fsm._on_turn_notification(state, method, {"threadId": "thread-1", "turnId": "turn-1"})

    assert next_state is state
    (effect,) = effects
    assert effect == fsm.ProtocolEffect(
        fsm.EffectKind.EMIT_PROGRESS,
        {
            "kind": "suppressed_native_tool_blocked",
            "blocked_method": method,
            "blocked_native_tool": True,
            "thread_id": "thread-1",
            "turn_id": "turn-1",
        },
    )


@pytest.mark.parametrize("params", [{"threadId": "th-1", "turnId": "t-1"}, {}])
def test_transition_rejects_elicitation_server_request_with_error_reply(params: dict[str, object]) -> None:
    from core.stdio_resident import codex_protocol_fsm as fsm

    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE, thread_id="th-1", turn_id="t-1", suppress_tools=True, zero_canon=False
    )
    method = "mcpServer/elicitation/request"
    frame: dict[str, object] = {"jsonrpc": "2.0", "id": 99, "method": method, "params": params}
    _, effects = fsm.transition(state, fsm.ProtocolEvent(fsm.EventKind.SERVER_FRAME, frame))

    error = {"code": -32001, "message": "elicitation disabled"}
    blocked = {"kind": "suppressed_native_tool_blocked", "blocked_method": method, "blocked_native_tool": True}
    assert tuple(effects) == (
        fsm.ProtocolEffect(fsm.EffectKind.SEND_FRAME, {"jsonrpc": "2.0", "id": 99, "error": error}),
        fsm.ProtocolEffect(fsm.EffectKind.EMIT_PROGRESS, {**blocked, "thread_id": "th-1", "turn_id": "t-1"}),
    )


def test_attach_logs_redacted_bearer(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(wire, "read_native_mcp_flag", lambda _env: True)
    params: dict[str, object] = {}
    with caplog.at_level("DEBUG", logger=wire.__name__):
        assert wire.attach_codex_mcp_config(params, scope=_scope()) is True

    assert "codex_mcp_attached:" in caplog.text
    assert "<REDACTED>" in caplog.text
    assert TOKEN not in caplog.text
    assert "/<redacted>" in caplog.text and URL not in caplog.text
    assert params["config"] == {"mcp_servers": EXPECTED_SERVERS}


def test_redact_malformed_url_and_userinfo() -> None:
    cases = {
        "http://user:pass@127.0.0.1:1/mcp/secret": "http://127.0.0.1:1/<redacted>",
        "http://127.0.0.1:badport/mcp/secret": "<REDACTED>",
        "http://[::1/mcp": "<REDACTED>",
    }
    for url, expected in cases.items():
        redacted = wire.redact_mcp_config({"mcp_servers": {"bridge": {"url": url}}})
        assert redacted == {"mcp_servers": {"bridge": {"url": expected}}}
        assert not any(leak in str(redacted) for leak in ("user", "pass", "secret"))


@pytest.mark.parametrize("header", ["Authorization", "authorization", "AUTHORIZATION"])
def test_redact_hides_authorization_without_mutation(header: str) -> None:
    headers = {header: f"Bearer {TOKEN}", "X-Trace": "1"}
    cfg: dict[str, object] = {"k": 1, "mcp_servers": {"bridge": {"url": URL, "http_headers": headers}}}
    redacted_url = "/".join(URL.split("/")[:3]) + "/<redacted>"
    expected = {"url": redacted_url, "http_headers": {header: "<REDACTED>", "X-Trace": "1"}}
    assert wire.redact_mcp_config(cfg) == {"k": 1, "mcp_servers": {"bridge": expected}}
    assert headers[header] == f"Bearer {TOKEN}"
    assert wire.redact_mcp_config({"k": 1}) == {"k": 1}
