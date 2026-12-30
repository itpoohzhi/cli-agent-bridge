from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.exec_profile_codex_context import encode_codex_v2_turn, prepare_codex_v2_turn
from core.exec_profile_types import ExecPlan
from core.stdio_resident import codex_driver, codex_mcp_wire, codex_protocol_fsm
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import (
    EffectKind,
    EventKind,
    ProtocolEvent,
    ProtocolPhase,
    ProtocolState,
    transition,
)
from core.stdio_resident.codex_system_policy import compute_codex_policy_fp
from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec, TurnWireSessionScope

MCP = "BRIDGE_CODEX_NATIVE_MCP_ENABLED"
SYSTEM = "BRIDGE_CODEX_NATIVE_SYSTEM_INSTRUCTIONS_ENABLED"
TOKEN = "test-only-bearer-173"
PATH = "/mcp/test-only-capability-819"
ORIGIN = "http://127.0.0.1:41234"
PROMPT = "Look up the answer."
ITEM = "lookup-call-1"


class _Handle:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.replies: deque[dict[str, Any]] = deque()
        self.thread = ""
        self.turn = ""
        self.driver = _new_driver(self)

    def requests(self, method: str) -> list[dict[str, Any]]:
        return [frame for frame in self.frames if frame.get("method") == method]

    def params(self, method: str) -> dict[str, Any]:
        return self.requests(method)[-1]["params"]

    def write(self, payload: str | bytes) -> bool:
        for line in payload.splitlines():
            frame = json.loads(line)
            self.frames.append(frame)
            if "id" not in frame or "method" not in frame:
                continue
            method = frame["method"]
            result: dict[str, Any] = {}
            if method == "thread/start":
                self.thread = f"thread-{len(self.requests(method))}"
                result = {"thread": {"id": self.thread}}
            elif method == "turn/start":
                self.turn = f"turn-{len(self.requests(method))}"
                result = {"turn": {"id": self.turn, "status": "inProgress", "items": []}}
            self.replies.append({"id": frame["id"], "result": result})
        return True

    def read_stdout_line(self, timeout_s: float) -> SimpleNamespace | None:
        return SimpleNamespace(line=json.dumps(self.replies.popleft())) if self.replies else None

    def prepare(self, ctx: dict[str, Any]) -> None:
        prepare_codex_v2_turn(self.driver, cast(Any, self), ctx, 1.0, usage_guard_enabled=False)

    def start(self, ctx: dict[str, Any]) -> None:
        self.write(encode_codex_v2_turn(self.driver, PROMPT, turn_context=ctx))
        reply = self.read_stdout_line(1.0)
        assert reply is not None
        self.driver.decode_line(reply.line)

    def notify(self, method: str, **params: Any) -> object:
        return self.driver.decode_line(json.dumps({"method": method, "params": params}))

    def finish(self, status: str) -> None:
        turn = {"id": self.turn, "status": status, "items": []}
        self.notify("turn/completed", threadId=self.thread, turn=turn)


def _new_driver(h: _Handle) -> CodexAppServerV2Driver:
    driver = CodexAppServerV2Driver()
    driver._state = ProtocolState(phase=ProtocolPhase.INITIALIZED)
    driver._bind_handle_state(cast(Any, h), driver._ctx())
    return driver


def _spec() -> TurnMcpSessionSpec:
    return TurnMcpSessionSpec(
        mcp_url=ORIGIN + PATH,
        bearer_token=TOKEN,
        server_name="bridge",
        emulate_tools=True,
        allowed_tool_names=frozenset({"lookup"}),
        tool_schemas_digest="a" * 64,
        persistent_gateway=True,
        gateway_kind="persistent",
        gateway_epoch=1,
    )


@pytest.fixture(autouse=True)
def _empty_dynamic_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.runtime_env.read_config_snapshot", lambda _path: {})


def _context(**overrides: Any) -> dict[str, Any]:
    defaults = {"env": {MCP: "true", "OTHER": "1"}, "cwd": "/tmp", "suppress_builtin_tools": True}
    return {**defaults, **overrides}


def test_prepare_encode_attaches_mcp_and_strips_on_service_tier_env(
    caplog: pytest.LogCaptureFixture,
) -> None:
    h, ctx = _Handle(), _context(service_tier="priority")
    caplog.set_level(logging.DEBUG)
    with TurnWireSessionScope.bind(_spec()):
        h.prepare(ctx)
        h.start(ctx)

    params = h.params("thread/start")
    servers = params["config"]["mcp_servers"]
    assert len(servers) == 1
    server = next(iter(servers.values()))
    assert server["url"] == ORIGIN + PATH
    headers = {key.lower(): value for key, value in server["http_headers"].items()}
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert codex_mcp_wire.NATIVE_MCP_BASE_INSTRUCTIONS in params["baseInstructions"]
    assert codex_mcp_wire.NATIVE_MCP_DEVELOPER_INSTRUCTIONS in params["developerInstructions"]
    for instructions in (params["baseInstructions"], params["developerInstructions"]):
        assert not re.search(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?>", instructions)

    turn = h.params("turn/start")
    assert turn.get("serviceTier", params.get("serviceTier")) == "priority"
    assert "mcp_servers" not in (turn.get("config") or {})
    state = h.driver.protocol_state
    policy = state.native_mcp.thread_policy
    assert policy is not None
    assert state.policy_fp == compute_codex_policy_fp(
        base_instructions=params["baseInstructions"], developer_instructions=params["developerInstructions"],
        suppress_tools=True, zero_canon=False, native_enabled=False,
        mcp_policy_fp=codex_mcp_wire.native_mcp_policy_digest(policy),
    )
    for output in (repr(state.policy_fp), repr(state), caplog.text):
        assert TOKEN not in output and PATH not in output


@pytest.mark.parametrize("drift", ["schemas", "tools", "epoch", "flag"])
@pytest.mark.parametrize(("custom", "enforce"), [(False, False), (True, False), (False, True)])
def test_warm_thread_reuses_on_same_policy_and_restarts_on_drift(
    drift: str, custom: bool, enforce: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if enforce:
        monkeypatch.setattr("core.exec_profile_codex_context.read_commentary_mode", lambda: "enforce")
    h, spec = _Handle(), _spec()
    ctx = _context(**({"developer_instructions": "Custom override"} if custom else {}))
    if custom:
        ctx["env"][SYSTEM] = "false"
    next_ctx = {**ctx, "env": dict(ctx["env"])}
    next_spec = {
        "schemas": replace(spec, tool_schemas_digest="b" * 64),
        "tools": replace(spec, allowed_tool_names=frozenset({"lookup", "search"})),
        "epoch": replace(spec, gateway_epoch=2),
        "flag": spec,
    }[drift]
    if drift == "flag":
        next_ctx["env"][MCP] = "false"
    with TurnWireSessionScope.bind(spec):
        h.prepare(ctx)
        assert h.driver.protocol_state.native_mcp.thread_policy is not None
        h.start(ctx)
        h.finish("completed")
        h.prepare(ctx)
    assert len(h.requests("thread/start")) == 1
    with TurnWireSessionScope.bind(next_spec):
        h.prepare(next_ctx)
    assert len(h.requests("thread/start")) == 2
    params = h.params("thread/start")
    assert ("mcp_servers" in (params.get("config") or {})) == (drift != "flag")
    if custom:
        directive = codex_mcp_wire.NATIVE_MCP_DEVELOPER_INSTRUCTIONS
        assert params["developerInstructions"].replace(directive, "").strip() == "Custom override"


def test_post_cancel_drain_allows_mcp_completed_then_reuses_thread() -> None:
    h, ctx = _Handle(), _context()
    with TurnWireSessionScope.bind(_spec()):
        h.prepare(ctx)
        h.start(ctx)
        server = next(iter(h.params("thread/start")["config"]["mcp_servers"]))
        item = {
            "id": ITEM, "type": "mcpToolCall", "server": server, "tool": "lookup",
            "arguments": {}, "status": "inProgress",
        }
        ids = {"threadId": h.thread, "turnId": h.turn}
        started = h.notify("item/started", **ids, item=item)
        assert "builtin_tool_event_forbidden" not in repr(started)
        item_digest = hashlib.sha256(ITEM.encode("utf-8")).hexdigest()
        state_repr = repr(h.driver.protocol_state)
        assert item_digest in state_repr and ITEM not in state_repr
        binding = h.driver.protocol_state.native_mcp

        interrupt = h.driver.build_cancel_payload()
        assert interrupt is not None
        h.write(interrupt)
        assert h.params("turn/interrupt") == ids
        assert h.driver.protocol_state.native_mcp == binding

        completed = {**item, "status": "completed", "result": {"content": []}}
        result = h.notify("item/completed", **ids, item=completed)
        assert "builtin_tool_event_forbidden" not in repr(result)
        h.finish("interrupted")
        assert h.driver.protocol_state.phase is ProtocolPhase.CANCELLED
        state_repr = repr(h.driver.protocol_state)
        assert item_digest not in state_repr and ITEM not in state_repr
        assert not h.driver.protocol_state.native_mcp.allowed_mcp_items
        h.prepare(ctx)
    assert len(h.requests("thread/start")) == 1


@pytest.mark.parametrize("mode", ["zero_canon", "server_exec"])
def test_zero_canon_and_server_exec_never_receive_mcp_servers(mode: str) -> None:
    h = _Handle()
    ctx = _context(suppress_builtin_tools=False, zero_canon=mode == "zero_canon")
    if mode == "server_exec":
        ctx["exec_plan"] = ExecPlan("ro", "ro", "server", "/tmp", None, "test", None, 1)
    with TurnWireSessionScope.bind(_spec()):
        h.prepare(ctx)
        h.start(ctx)
    for method in ("thread/start", "turn/start"):
        assert "mcp_servers" not in (h.params(method).get("config") or {})
    assert TOKEN not in repr(h.frames)


def test_custom_developer_override_keeps_native_mcp_directive() -> None:
    h = _Handle()
    with TurnWireSessionScope.bind(_spec()):
        h.prepare(_context(developer_instructions="Custom rules"))
    instructions = h.params("thread/start")["developerInstructions"]
    assert codex_mcp_wire.NATIVE_MCP_DEVELOPER_INSTRUCTIONS in instructions
    assert "Custom rules" in instructions


def test_start_turn_rejects_mismatched_native_mcp_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[ProtocolEvent] = []

    def record(state: ProtocolState, event: ProtocolEvent) -> Any:
        if event.kind is EventKind.START_TURN:
            events.append(event)
        return transition(state, event)

    monkeypatch.setattr(codex_driver, "transition", record, raising=False)
    monkeypatch.setattr(codex_protocol_fsm, "transition", record)
    spec, ctx = _spec(), _context()
    states: list[ProtocolState] = []
    for bound_spec in (spec, replace(spec, gateway_epoch=2)):
        h = _Handle()
        with TurnWireSessionScope.bind(bound_spec):
            h.prepare(ctx)
            states.append(h.driver.protocol_state)
            h.start(ctx)
    original, drifted = events
    state = states[0]
    assert original.payload is not None and drifted.payload is not None
    plan = cast(Any, drifted.payload["native_mcp_plan"])
    policy = state.native_mcp.thread_policy
    assert plan is not None and policy is not None and plan.policy != policy
    event = replace(original, payload={**original.payload, "native_mcp_plan": plan})
    nxt, effects = transition(state, event)
    assert nxt.phase is ProtocolPhase.FAILED
    assert nxt.error_code == "resident_protocol_failed"
    assert "native_mcp_policy_mismatch" in (nxt.error_message or "")
    assert all(eff.kind is not EffectKind.SEND_FRAME for eff in effects)
