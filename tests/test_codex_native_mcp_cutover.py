import json
import re
from dataclasses import replace
from hashlib import sha256
from inspect import Parameter, signature
from typing import Any, is_typeddict

import pytest

from core.prompt_rendering import _TOOL_CALL_MARKER_RE  # pyright: ignore[reportPrivateUsage]
from core.stdio_resident import codex_mcp_wire as wire, codex_protocol_fsm as fsm
from core.stdio_resident.codex_system_policy import can_reuse_codex_policy, compute_codex_policy_fp
from core.stdio_resident.codex_tool_suppression import (
    SUPPRESSION_BASE_INSTRUCTIONS,
    SUPPRESSION_DEVELOPER_INSTRUCTIONS,
)
from core.stdio_resident.mcp_capture_server import TurnMcpSessionSpec, TurnWireSessionScope

SERVER, TOOL, THREAD, TURN = "capture", "lookup", "thread-1", "turn-1"
URL = "http://127.0.0.1:1/private-route-a"
PROGRESS = "item/mcpToolCall/progress"
ELICIT = "mcpServer/elicitation/request"
STARTED, COMPLETED = "item/started", "item/completed"
TOOL_ITEMS = (
    "commandExecution", "fileChange", "dynamicToolCall", "collabAgentToolCall",
    "webSearch", "imageView", "sleep", "imageGeneration", "subAgentActivity", "hookPrompt",
)


def _call(fn: Any, /, **values: Any) -> Any:
    if is_typeddict(fn):
        return fn(**values)
    kwargs = {}
    for name, param in signature(fn).parameters.items():
        if param.kind in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD):
            continue
        if name in values:
            kwargs[name] = values[name]
        elif param.default is Parameter.empty:
            kwargs[name] = False if param.annotation in (bool, "bool") else None
    return fn(**kwargs)


def _spec(**changes: object) -> TurnMcpSessionSpec:
    return _call(TurnMcpSessionSpec, **{
        "server_name": SERVER, "allowed_tool_names": frozenset({TOOL}), "mcp_url": URL,
        "bearer_token": "private-token-a", "tool_schemas_digest": "a" * 64,
        "gateway_kind": "persistent", "gateway_epoch": 1, "emulate_tools": True, **changes,
    })


def _policy(**changes: object) -> wire.NativeMcpPolicy:
    policy = wire.build_native_mcp_policy(_spec(**changes))
    assert policy is not None
    return policy


def test_native_instructions_tag_free_and_off_path_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, developer = wire.native_mcp_instruction_pair()
    combined = f"{base}\n{developer}"
    assert not _TOOL_CALL_MARKER_RE.search(combined)
    assert not re.search(r"</?[A-Za-z][^>]*>", combined)
    assert "MCP" in combined and "# Tool calling protocol" in combined
    assert re.search(r"\bignor(?:e|ed|ing)\b", combined, re.IGNORECASE)
    assert base != SUPPRESSION_BASE_INSTRUCTIONS
    assert developer != SUPPRESSION_DEVELOPER_INSTRUCTIONS
    dumps = json.dumps
    serialized: list[tuple[dict[str, object], dict[str, Any]]] = []

    def record(payload: Any, **kwargs: Any) -> str:
        if isinstance(payload, dict):
            serialized.append((payload, kwargs))
        return dumps(payload, **kwargs)

    monkeypatch.setattr(json, "dumps", record)
    namespace = compute_codex_policy_fp.__globals__
    for name, value in tuple(namespace.items()):
        if value is dumps:
            monkeypatch.setitem(namespace, name, record)
    fp = _call(compute_codex_policy_fp, mcp_policy_fp="",
               base_instructions=SUPPRESSION_BASE_INSTRUCTIONS,
               developer_instructions=SUPPRESSION_DEVELOPER_INSTRUCTIONS)
    (legacy, options), = serialized
    assert len(legacy) == 6 and not any("mcp" in key.lower() for key in legacy)
    assert fp == sha256(dumps(legacy, **options).encode()).hexdigest()


def test_native_mcp_policy_digest_secret_free_and_sensitive() -> None:
    first = _policy()
    second = _policy(bearer_token="private-token-b", mcp_url=URL.replace("-a", "-b"))
    digest = wire.native_mcp_policy_digest
    assert digest(first) == digest(second)
    for policy in (first, second):
        for suffix in ("a", "b"):
            for secret in (f"private-token-{suffix}", f"/private-route-{suffix}"):
                assert secret not in repr(policy) and secret not in digest(policy)
    for key, value in (
        ("server_name", "other"), ("allowed_tool_names", frozenset({"other"})),
        ("tool_schemas_digest", "b" * 64), ("gateway_kind", "ephemeral"), ("gateway_epoch", 2),
    ):
        assert digest(_policy(**{key: value})) != digest(first)


def test_build_native_mcp_policy_rejects_bad_epoch_or_digest() -> None:
    for epoch in (0, -1, True):
        assert wire.build_native_mcp_policy(_spec(gateway_epoch=epoch)) is None
    assert wire.build_native_mcp_policy(_spec(tool_schemas_digest="")) is None


def test_can_reuse_codex_policy_checks_mcp_before_override_without_directive() -> None:
    old, new = sorted(
        (name for name in signature(can_reuse_codex_policy).parameters
         if "mcp" in name and ("fp" in name or "fingerprint" in name)),
        key=lambda name: name == "mcp_policy_fp",
    )
    for before, after in (("", ""), ("d", "d"), ("d", "e"), ("", "d"), ("d", "")):
        assert _call(
            can_reuse_codex_policy, override_without_directive=True, native_enabled=False,
            thread_native_promoted=False, thread_id=THREAD, has_directive=False,
            **{old: before, new: after},
        ) is (before == after)


def _notice(item_id: str = "item-1", **item_fields: object) -> dict[str, object]:
    return {"threadId": THREAD, "turnId": TURN, "item": {
        "type": "mcpToolCall", "id": item_id, "server": SERVER, "tool": TOOL,
        **item_fields,
    }}


def _reduce(binding: wire.NativeMcpBinding, method: str,
            params: dict[str, object], **flags: bool):
    return wire.reduce_native_mcp_notification(
        binding, method, params, thread_id=THREAD, turn_id=TURN,
        **{"suppress_tools": True, "zero_canon": False, "server_plan": False, **flags},
    )


def _binding() -> wire.NativeMcpBinding:
    policy = _policy()
    return wire.open_native_mcp_turn(wire.NativeMcpBinding(policy), wire.NativeMcpTurnPlan(True, policy))


def test_reduce_lifecycle_started_progress_completed() -> None:
    binding = _binding()
    progress = {"threadId": THREAD, "turnId": TURN, "itemId": "item-1", "message": "working"}
    assert _reduce(binding, COMPLETED, _notice())[0] == "reject"
    assert _reduce(binding, PROGRESS, progress)[0] == "reject"
    outcome, active = _reduce(binding, STARTED, _notice())
    assert outcome == "activity" and len(active.allowed_mcp_items) == 1
    assert _reduce(active, PROGRESS, progress) == ("noop", active)
    contradiction = {**progress, "item": _notice("other")["item"]}
    assert _reduce(active, PROGRESS, contradiction)[0] == "reject"
    assert _reduce(active, PROGRESS, {**progress, "itemId": "other"})[0] == "reject"
    outcome, completed = _reduce(active, COMPLETED, _notice())
    assert outcome == "activity" and not completed.allowed_mcp_items
    assert completed.seen_mcp_item_ids == frozenset({sha256(b"item-1").hexdigest()})
    assert "item-1" not in completed.seen_mcp_item_ids
    assert _reduce(completed, STARTED, _notice())[0] == "reject"
    assert _reduce(completed, PROGRESS, progress)[0] == "reject"
    for params in (_notice(server="foreign"), _notice(tool="foreign"),
                   {**_notice(), "threadId": "foreign"}, {**_notice(), "turnId": "foreign"}):
        assert _reduce(binding, STARTED, params)[0] == "reject"
    for key in ("threadId", "turnId"):
        incomplete = _notice()
        _ = incomplete.pop(key)
        assert _reduce(binding, STARTED, incomplete)[0] == "reject"
    assert _reduce(binding, ELICIT, progress)[0] == "legacy"  # handled by FSM fail-closed elicitation guard
    for flags in ({"zero_canon": True}, {"server_plan": True}, {"suppress_tools": False}):
        assert _reduce(binding, STARTED, _notice(), **flags)[0] == "reject"
    assert _reduce(replace(binding, mode="deny"), STARTED, _notice())[0] == "reject"
    for kind in TOOL_ITEMS:
        assert _reduce(binding, STARTED, _notice(type=kind))[0] == "legacy"


def test_reduce_max_items_cap_1024() -> None:
    binding = _binding()
    for index in range(1024):
        outcome, binding = _reduce(binding, STARTED, _notice(str(index)))
        assert outcome == "activity", index
        outcome, binding = _reduce(binding, COMPLETED, _notice(str(index)))
        assert outcome == "activity" and not binding.allowed_mcp_items, index
    assert len(binding.seen_mcp_item_ids) == 1024
    assert _reduce(binding, STARTED, _notice("1024"))[0] == "reject"


def test_resolve_native_mcp_turn_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec()
    scope = _call(TurnWireSessionScope, **{
        name: spec for name, param in signature(TurnWireSessionScope).parameters.items()
        if "spec" in name or "TurnMcpSessionSpec" in str(param.annotation)
    })
    defaults = {"scope": scope, "suppress_tools": True, "zero_canon": False, "server_plan": False}
    monkeypatch.setattr(wire, "read_native_mcp_flag", lambda *a, **k: False)
    plan, config = wire.resolve_native_mcp_turn({}, **defaults)
    assert plan.policy is None and config is None
    monkeypatch.setattr(wire, "read_native_mcp_flag", lambda *a, **k: True)
    for changes in ({"scope": None}, {"zero_canon": True}, {"server_plan": True}, {"suppress_tools": False}):
        plan, config = wire.resolve_native_mcp_turn({}, **{**defaults, **changes})
        assert plan.policy is None and config is None
    plan, config = wire.resolve_native_mcp_turn({}, **defaults)
    assert plan == wire.NativeMcpTurnPlan(True, _policy()) and config is not None and SERVER in repr(config)


def _start_thread(plan: wire.NativeMcpTurnPlan, servers: dict[str, object]):
    state = fsm.ProtocolState(phase=fsm.ProtocolPhase.INITIALIZED)
    state, effects = fsm.transition(state, fsm.ProtocolEvent(fsm.EventKind.START_THREAD, {
        "config": {"mcp_servers": servers}, "native_mcp_plan": plan,
        "suppress_tools": True, "zero_canon": False, "server_plan": False,
    }))
    request = next(e.payload for e in effects if e.kind == fsm.EffectKind.SEND_FRAME
                   and e.payload.get("method") == "thread/start")
    return state, request


def _server_event(**fields: object) -> fsm.ProtocolEvent:
    return fsm.ProtocolEvent(fsm.EventKind.SERVER_FRAME, {"jsonrpc": "2.0", **fields})


def _active_turn() -> fsm.ProtocolState:
    plan = wire.NativeMcpTurnPlan(True, _policy())
    state, request = _start_thread(plan, {SERVER: {"url": URL}})
    assert SERVER in repr(request) and "mcp_servers" in repr(request)
    state, _ = fsm.transition(state, _server_event(id=request["id"], result={"thread": {"id": THREAD}}))
    payload: dict[str, object] = {"params": {"threadId": THREAD, "input": [{"type": "text", "text": "test"}]},
                                  "suppress_tools": True, "zero_canon": False, "server_plan": False}
    for candidate in (payload, {**payload, "native_mcp_plan": wire.NativeMcpTurnPlan(False, None)}):
        failed, effects = fsm.transition(state, fsm.ProtocolEvent(fsm.EventKind.START_TURN, candidate))
        assert failed.phase is fsm.ProtocolPhase.FAILED
        assert "native_mcp_policy_mismatch" in (failed.error_message or "")
        assert all(e.kind is not fsm.EffectKind.SEND_FRAME for e in effects)
    state, _ = fsm.transition(state, fsm.ProtocolEvent(fsm.EventKind.START_TURN, {**payload, "native_mcp_plan": plan}))
    params = {"threadId": THREAD, "turn": {"id": TURN, "status": "inProgress", "items": []}}
    return fsm.transition(state, _server_event(method="turn/started", params=params))[0]


def test_fsm_admits_allowed_mcp_blocks_elicitation_foreign_and_strips_untrusted_config() -> None:
    for requested in (True, False):
        _, request = _start_thread(wire.NativeMcpTurnPlan(requested, None), {"untrusted": {"url": URL}})
        assert "mcp_servers" not in repr(request) and "untrusted" not in repr(request)
    state = _active_turn()
    for method, params in (
        (STARTED, _notice(status="inProgress")),
        (PROGRESS, {"threadId": THREAD, "turnId": TURN, "itemId": "item-1", "message": "working"}),
        (COMPLETED, _notice(status="completed")),
    ):
        state, effects = fsm.transition(state, _server_event(method=method, params=params))
        assert state.phase != fsm.ProtocolPhase.FAILED
        if method == PROGRESS:
            assert any(effect.kind == fsm.EffectKind.EMIT_PROGRESS and effect.payload.get("kind") == PROGRESS
                       for effect in effects)
    elicitation = {"threadId": THREAD, "turnId": TURN, "serverName": SERVER, "message": "Confirm?"}
    state, effects = fsm.transition(state, _server_event(method=ELICIT, id=71, params=elicitation))
    assert state.phase != fsm.ProtocolPhase.FAILED
    assert any(effect.kind == fsm.EffectKind.SEND_FRAME and effect.payload.get("id") == 71
               and isinstance((err := effect.payload.get("error")), dict) and err.get("code") == -32001 for effect in effects)
    state, effects = fsm.transition(state, _server_event(method=STARTED, params=_notice(server="foreign")))
    assert state.phase == fsm.ProtocolPhase.FAILED
    assert any(effect.kind == fsm.EffectKind.EMIT_ERROR
               and "builtin_tool_event_forbidden" in repr(effect.payload) for effect in effects)


def test_code_mode_host_follows_native_mcp_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from typing import cast
    from core.exec_profile_codex_context import _thread_event_and_policy  # pyright: ignore[reportPrivateUsage]
    from core.stdio_resident.codex_tool_suppression import build_codex_turn_options

    flag = "BRIDGE_CODEX_NATIVE_MCP_ENABLED"
    monkeypatch.setattr("core.stdio_resident.gateway_policy.read_config_snapshot", lambda _p: {})
    envelope = SimpleNamespace(zero_canon=False, review_profile="", slot_profile="tools-suppressed", identity=SimpleNamespace(zero_canon=False))
    zc_envelope = SimpleNamespace(zero_canon=True, review_profile="", slot_profile="tools-suppressed", identity=SimpleNamespace(zero_canon=True))
    opts_on = cast(list[str], build_codex_turn_options({"env": {flag: "true"}}, envelope)["cli_args"])
    opts_off = cast(list[str], build_codex_turn_options({"env": {flag: "false"}}, envelope)["cli_args"])
    opts_zc = build_codex_turn_options({"env": {flag: "true"}}, zc_envelope).get("cli_args", ())
    assert {"features.code_mode_host=true", "features.code_mode=false", "features.shell_tool=false"} <= set(opts_on)
    assert "features.code_mode_host=false" in opts_off and "features.code_mode_host=true" not in opts_zc
    with TurnWireSessionScope.bind(_spec()):
        for raw, enabled in (("true", True), ("false", False)):
            ev, _, _ = _thread_event_and_policy({"env": {flag: raw}, "suppress_builtin_tools": True}, False)
            cfg = cast(dict[str, Any], ev.payload["config"])
            features = cast(dict[str, bool], cfg["features"])
            assert features["code_mode_host"] is enabled and features["code_mode"] is False
            assert ("mcp_servers" in cfg) is enabled
        monkeypatch.setattr("core.stdio_resident.gateway_policy.read_config_snapshot", lambda _p: {flag: True})
        ev_cached, _, _ = _thread_event_and_policy({"env": {flag: "true"}, "suppress_builtin_tools": True}, False, mcp_result=(wire.NativeMcpTurnPlan(False, None), None))
        assert cast(dict[str, bool], cast(dict[str, Any], ev_cached.payload["config"])["features"])["code_mode_host"] is False


@pytest.mark.parametrize("kind", TOOL_ITEMS)
def test_fsm_rejects_other_10_tool_items_on_active_mcp_turn(kind: str) -> None:
    state, effects = fsm.transition(_active_turn(), fsm.ProtocolEvent(fsm.EventKind.SERVER_FRAME, {
        "jsonrpc": "2.0", "method": STARTED, "params": _notice(type=kind),
    }))
    assert state.phase == fsm.ProtocolPhase.FAILED
    assert any(effect.kind == fsm.EffectKind.EMIT_ERROR
               and "builtin_tool_event_forbidden" in repr(effect.payload) for effect in effects)
