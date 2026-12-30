"""Pure zero-I/O protocol FSM for Codex app-server v2 (0.173.0)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TypeAlias, cast
from core import exec_profile_codex_wire as codex_wire
from core.context_overflow_wire import OVERFLOW_ERROR_CODE, is_context_overflow_text
from core.stdio_resident import codex_commentary_policy as ccp, codex_mcp_wire as cmw, codex_reasoning_summary as crs, codex_service_tier as cst, codex_system_policy as csp, rate_limit_env as rle, retry_strategy as rs, sampling_guard as sg

JsonMap: TypeAlias = Mapping[str, object]


class ProtocolPhase(str, Enum):
    IDLE, INITIALIZING, INITIALIZED = "IDLE", "INITIALIZING", "INITIALIZED"
    THREAD_STARTING, THREAD_READY, TURN_ACTIVE = "THREAD_STARTING", "THREAD_READY", "TURN_ACTIVE"
    COMPLETED, FAILED, CANCELLED = "COMPLETED", "FAILED", "CANCELLED"


class EventKind(str, Enum):
    START_INITIALIZE, START_THREAD, START_TURN = "start_initialize", "start_thread", "start_turn"
    SERVER_FRAME, CANCEL_TURN = "server_frame", "cancel_turn"
    ADVANCE_EPOCH, TRANSPORT_ERROR = "advance_epoch", "transport_error"


class EffectKind(str, Enum):
    SEND_FRAME, EMIT_DELTA, EMIT_TURN_ACK = "send_frame", "emit_delta", "emit_turn_ack"
    EMIT_TERMINAL, EMIT_ERROR = "emit_terminal", "emit_error"
    EMIT_PROGRESS = "emit_progress"


@dataclass(frozen=True)
class ProtocolEvent:
    kind: EventKind
    payload: JsonMap = field(default_factory=dict[str, object])
    epoch: int | None = None
    flag_state: cst.LiveFastFlagState | None = None
    track_commentary: bool = False

@dataclass(frozen=True)
class ProtocolEffect:
    kind: EffectKind
    payload: JsonMap = field(default_factory=dict[str, object])

@dataclass(frozen=True)
class ProtocolState:
    phase: ProtocolPhase = ProtocolPhase.IDLE
    epoch: int = 0
    next_request_id: int = 1
    pending_request_id: int | str | None = None
    interrupt_request_id: int | str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    zero_canon: bool = False
    suppress_tools: bool = False
    requested_model: str | None = None
    requested_effort: str | None = None
    actual_model: str | None = None
    actual_effort: str | None = None
    user_agent: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    pending_utf8: bytes = b""
    retry_errors_seen: int = 0
    retry_policy: rs.RetryPolicySnapshot | None = None
    requested_service_tier: str | None = None
    actual_service_tier: str | None = None
    exec_plan: codex_wire.ExecPlan | None = None
    streamed_summary_items: tuple[str, ...] = ()
    saw_content_delta: bool = False
    strict_epoch: bool = True
    track_commentary: bool = False
    developer_instructions_enforce: bool = False
    policy_fp: str = ""
    native_promoted: bool = False
    native_mcp: cmw.NativeMcpBinding = cmw.NativeMcpBinding()
TransitionResult: TypeAlias = tuple[ProtocolState, tuple[ProtocolEffect, ...]]
_Handler: TypeAlias = Callable[[ProtocolState, JsonMap], TransitionResult]
_CmdHandler: TypeAlias = Callable[[ProtocolState, ProtocolEvent], TransitionResult]

_DELTAS: Mapping[str, str] = {"item/agentMessage/delta": "content", "item/reasoning/textDelta": "reasoning", "item/reasoning/summaryTextDelta": "reasoning_summary"}
_ACTIVITY_METHODS: frozenset[str] = frozenset({"item/started", "item/completed", "item/mcpToolCall/progress", "thread/tokenUsage/updated", "thread/status/changed", "thread/settings/updated", "mcpServer/startupStatus/updated", "hook/started", "hook/completed", "account/rateLimits/updated", "turn/moderationMetadata"})
_THREAD_PHASES = frozenset((ProtocolPhase.INITIALIZED, ProtocolPhase.THREAD_READY, ProtocolPhase.COMPLETED, ProtocolPhase.CANCELLED))
_TURN_PHASES = frozenset((ProtocolPhase.THREAD_READY, ProtocolPhase.COMPLETED, ProtocolPhase.CANCELLED))
_TERMINAL_PHASES = frozenset((ProtocolPhase.FAILED, ProtocolPhase.COMPLETED, ProtocolPhase.CANCELLED))

def _as_map(val: object) -> JsonMap | None:
    return cast(JsonMap, val) if isinstance(val, Mapping) else None


def _str(val: object) -> str | None:
    return val if isinstance(val, str) and val else None


def _rpc(method: str, params: JsonMap, rid: int | None = None) -> ProtocolEffect:
    frame: dict[str, object] = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        frame["id"], frame["params"] = rid, params
    return ProtocolEffect(EffectKind.SEND_FRAME, frame)

def _fail(s: ProtocolState, code: str, msg: str) -> TransitionResult:
    nxt = replace(s, native_mcp=cmw.close_native_mcp_turn(s.native_mcp), phase=ProtocolPhase.FAILED, pending_request_id=None, interrupt_request_id=None, error_code=code, error_message=msg, retry_errors_seen=0, retry_policy=None, streamed_summary_items=(), saw_content_delta=False)
    return nxt, (ProtocolEffect(EffectKind.EMIT_ERROR, {"code": code, "message": msg}),)

def _term(s: ProtocolState, phase: ProtocolPhase, status: str, bump: bool = False) -> TransitionResult:
    nxt = replace(s, native_mcp=cmw.close_native_mcp_turn(s.native_mcp), phase=phase, epoch=s.epoch + int(bump), pending_request_id=None, interrupt_request_id=None, retry_errors_seen=0, retry_policy=None, streamed_summary_items=(), saw_content_delta=False)
    return nxt, (ProtocolEffect(EffectKind.EMIT_TERMINAL, {"status": status, "thread_id": s.thread_id, "turn_id": s.turn_id}),)

def _err(err: object, default: str) -> str:
    return rle.error_text(err, default)


def _rpc_error_code(msg: str) -> str:
    return OVERFLOW_ERROR_CODE if is_context_overflow_text(msg) else "resident_protocol_failed"


def _extract_id(res: JsonMap | None, obj: str, flat: str) -> str | None:
    if res is None:
        return None
    nested = _as_map(res.get(obj))
    return _str(nested.get("id")) if nested is not None else _str(res.get(flat))


def _start_initialize(s: ProtocolState, event: ProtocolEvent) -> TransitionResult:
    if s.phase is not ProtocolPhase.IDLE:
        return _fail(s, "resident_protocol_failed", "initialize requires IDLE")
    p = event.payload
    info = {"name": _str(p.get("client_name")) or "cli-agent-bridge", "version": _str(p.get("client_version")) or "1.0"}
    return replace(s, phase=ProtocolPhase.INITIALIZING, pending_request_id=1, next_request_id=2), (_rpc("initialize", {"clientInfo": info}, 1),)


@codex_wire.start_policy(_fail, thread=True)
def _start_thread(s: ProtocolState, event: ProtocolEvent) -> TransitionResult:
    if s.phase not in _THREAD_PHASES:
        return _fail(s, "resident_protocol_failed", "thread/start invalid phase")
    p = event.payload
    rid, zc = s.next_request_id, bool(p.get("zero_canon", s.zero_canon))
    st = bool(p.get("suppress_tools", p.get("emulate_tools", s.suppress_tools)))
    model, cwd = _str(p.get("model")), _str(p.get("cwd"))
    raw_tier = p.get("service_tier") if p.get("service_tier") is not None else p.get("serviceTier")
    service_tier = cst.validate_wire_service_tier(raw_tier, allow_default=False, flag_state=event.flag_state)
    params: dict[str, object] = {"ephemeral": bool(p.get("ephemeral", True))}
    params.update({k: v for k, v in (("model", model), ("cwd", cwd), ("serviceTier", service_tier)) if v is not None})
    allow_inst = zc or (st and not codex_wire.is_server_exec_plan(p.get("exec_plan")))
    base_inst, dev_inst = (_str(p.get("base_instructions")), _str(p.get("developer_instructions"))) if allow_inst else (None, None)
    params.update({k: v for k, v in (("baseInstructions", base_inst), ("developerInstructions", dev_inst)) if v is not None})
    raw_enf = p.get("developer_instructions_enforce")
    dev_enforce = bool(allow_inst and (raw_enf if isinstance(raw_enf, bool) else (dev_inst is not None and ccp.COMMENTARY_NO_STOP_DIRECTIVE in dev_inst)))
    raw_mp = p.get("native_mcp_plan")
    mp = raw_mp if isinstance(raw_mp, cmw.NativeMcpTurnPlan) else cmw.NativeMcpTurnPlan()
    tp = mp.policy if (allow_inst and not zc and mp.requested and mp.policy is not None) else None
    policy_fp = csp.compute_codex_policy_fp(base_instructions=base_inst, developer_instructions=dev_inst, suppress_tools=st, zero_canon=zc, native_enabled=bool(p.get("native_system_enabled", False)), mcp_policy_fp=cmw.native_mcp_policy_digest(tp)) if allow_inst else ""
    if zc or st:
        params["sandbox"], params["approvalPolicy"] = "read-only", "never"
    nxt = ProtocolState(phase=ProtocolPhase.THREAD_STARTING, epoch=s.epoch + 1, next_request_id=rid + 1, pending_request_id=rid, zero_canon=zc, suppress_tools=st, requested_model=model, requested_service_tier=service_tier, user_agent=s.user_agent, pending_utf8=s.pending_utf8, developer_instructions_enforce=dev_enforce, policy_fp=policy_fp, native_promoted=bool(allow_inst and p.get("native_system_enabled", False)), native_mcp=cmw.NativeMcpBinding(thread_policy=tp, mode="deny" if mp.requested else "legacy"))
    return nxt, (_rpc("thread/start", params, rid),)

@codex_wire.start_policy(_fail, thread=False)
def _start_turn(s: ProtocolState, event: ProtocolEvent) -> TransitionResult:
    if s.phase not in _TURN_PHASES or s.thread_id is None:
        return _fail(s, "resident_protocol_failed", "turn/start needs server threadId")
    p = event.payload
    raw_mp = p.get("native_mcp_plan")
    mp = raw_mp if isinstance(raw_mp, cmw.NativeMcpTurnPlan) else None
    thread_policy = s.native_mcp.thread_policy
    if (thread_policy is not None or (mp is not None and mp.requested)) and (mp is None or mp.policy != thread_policy):
        return _fail(s, "resident_protocol_failed", "native_mcp_policy_mismatch")
    nxt_mcp = cmw.open_native_mcp_turn(s.native_mcp, mp) if mp is not None else cmw.close_native_mcp_turn(s.native_mcp)
    rid, zc = s.next_request_id, bool(p.get("zero_canon", s.zero_canon))
    st = bool(p.get("suppress_tools", p.get("emulate_tools", s.suppress_tools)))
    raw_in = p.get("input")
    items: list[object] = list(cast(list[object], raw_in)) if isinstance(raw_in, list) else [{"type": "text", "text": str(p.get("prompt", ""))}]
    model, effort = _str(p.get("model")) or s.requested_model, _str(p.get("effort")) or s.requested_effort
    summary = crs.wire_summary_or_none(p.get("summary"), origin="turn/start")
    raw_tier = p.get("service_tier") if p.get("service_tier") is not None else p.get("serviceTier")
    wire_tier, next_tier = cst.resolve_turn_wire_tier_with_flag(raw_tier, s.requested_service_tier, cst.TurnWireTierRequest(model=model, current_model=s.requested_model, policy_resolved=bool(p.get("service_tier_resolved", False)), flag_state=event.flag_state))
    params: dict[str, object] = {"threadId": s.thread_id, "input": items}
    if model is not None:
        params["model"] = model
    if effort is not None:
        params["effort"] = effort
    if summary is not None:
        params["summary"] = summary
    if wire_tier is not None:
        params["serviceTier"] = wire_tier
    if zc or st:
        params["approvalPolicy"], params["sandboxPolicy"] = "never", {"type": "readOnly", "networkAccess": False}
    policy = rle.load_retry_policy_snapshot(zero_canon=zc)
    nxt = replace(s, native_mcp=nxt_mcp, phase=ProtocolPhase.TURN_ACTIVE, epoch=s.epoch + 1, pending_request_id=rid, interrupt_request_id=None, next_request_id=rid + 1, turn_id=None, zero_canon=zc, suppress_tools=st, requested_model=model, requested_effort=effort, requested_service_tier=next_tier, error_code=None, error_message=None, retry_errors_seen=0, retry_policy=policy, streamed_summary_items=(), saw_content_delta=False, strict_epoch=sg.pin_turn_ledger_config().strict_epoch, track_commentary=event.track_commentary)
    return nxt, (_rpc("turn/start", params, rid),)


def _cancel_turn(s: ProtocolState, _event: ProtocolEvent) -> TransitionResult:
    if s.phase is not ProtocolPhase.TURN_ACTIVE:
        return s, ()
    if s.thread_id and s.turn_id:
        if not sg.should_emit_codex_cancel(s.interrupt_request_id, strict_epoch=s.strict_epoch):
            return s, ()
        rid = s.next_request_id
        return replace(s, interrupt_request_id=rid, next_request_id=rid + 1), (_rpc("turn/interrupt", {"threadId": s.thread_id, "turnId": s.turn_id}, rid),)
    return _term(s, ProtocolPhase.CANCELLED, "interrupted", bump=True)

def _advance_epoch(s: ProtocolState, _event: ProtocolEvent) -> TransitionResult:
    active = s.phase in _TURN_PHASES or s.phase is ProtocolPhase.TURN_ACTIVE
    phase = ProtocolPhase.THREAD_READY if active and s.thread_id else s.phase
    return replace(s, native_mcp=cmw.close_native_mcp_turn(s.native_mcp), phase=phase, epoch=s.epoch + 1, turn_id=None, pending_request_id=None, interrupt_request_id=None, retry_errors_seen=0, streamed_summary_items=(), saw_content_delta=False), ()

def _on_handshake_frame(s: ProtocolState, frame: JsonMap) -> TransitionResult:
    if "id" not in frame or s.pending_request_id is None or frame.get("id") != s.pending_request_id:
        return s, ()
    if frame.get("error") is not None:
        return _fail(s, "resident_protocol_failed", _err(frame.get("error"), "rpc err"))
    res = _as_map(frame.get("result"))
    if res is None:
        return _fail(s, "resident_protocol_failed", "handshake missing result")
    if s.phase is ProtocolPhase.INITIALIZING:
        return replace(s, phase=ProtocolPhase.INITIALIZED, pending_request_id=None, user_agent=_str(res.get("userAgent"))), (_rpc("initialized", {}),)
    tid = _extract_id(res, "thread", "threadId")
    if tid is None:
        return _fail(s, "resident_protocol_failed", "thread/start missing threadId")
    nxt = replace(s, phase=ProtocolPhase.THREAD_READY, pending_request_id=None, thread_id=tid, actual_model=_str(res.get("model")), actual_effort=_str(res.get("reasoningEffort")), actual_service_tier=_str(res.get("serviceTier")))
    return nxt, ()


def _on_turn_response(s: ProtocolState, frame: JsonMap) -> TransitionResult:
    fid = frame.get("id")
    if s.interrupt_request_id is not None and fid == s.interrupt_request_id:
        if frame.get("error") is not None:
            return _fail(s, "resident_protocol_failed", _err(frame.get("error"), "rpc err"))
        return replace(s, interrupt_request_id=None), ()
    if s.pending_request_id is None or fid != s.pending_request_id:
        return s, ()
    if frame.get("error") is not None:
        msg = _err(frame.get("error"), "rpc err")
        return _fail(s, _rpc_error_code(msg), msg)
    res = _as_map(frame.get("result"))
    bound = _extract_id(res, "turn", "turnId") or s.turn_id
    obs_tier = _str(res.get("serviceTier")) if res is not None else None
    actual_tier = obs_tier or s.actual_service_tier
    return replace(s, pending_request_id=None, turn_id=bound, actual_service_tier=actual_tier), (ProtocolEffect(EffectKind.EMIT_TURN_ACK, {"thread_id": s.thread_id, "turn_id": bound}),)


def _on_turn_completed(s: ProtocolState, p: JsonMap) -> TransitionResult:
    turn = _as_map(p.get("turn"))
    if turn is None or p.get("threadId") != s.thread_id or s.turn_id is None or turn.get("id") != s.turn_id:
        return s, ()
    obs_tier = _str(turn.get("serviceTier")) or _str(p.get("serviceTier"))
    s = replace(s, actual_service_tier=obs_tier) if obs_tier is not None else s
    status = turn.get("status")
    if status == "completed":
        return _term(s, ProtocolPhase.COMPLETED, "completed")
    if status == "interrupted":
        return _term(s, ProtocolPhase.CANCELLED, "interrupted")
    if status == "failed":
        nxt, errs = _fail(s, "turn_failed", _err(turn.get("error"), "turn failed"))
        return nxt, (*errs, ProtocolEffect(EffectKind.EMIT_TERMINAL, {"status": "failed", "thread_id": s.thread_id, "turn_id": s.turn_id}))
    return _fail(s, "resident_protocol_failed", f"unexpected status: {status!r}")


def _on_delta(s: ProtocolState, channel: str, p: JsonMap) -> TransitionResult:
    delta = p.get("delta")
    if s.turn_id is None or p.get("threadId") != s.thread_id or p.get("turnId") != s.turn_id or not isinstance(delta, str):
        return s, ()
    dec = rs.on_useful_progress(rs.ReconnectState(seen=s.retry_errors_seen, terminal=s.phase in _TERMINAL_PHASES, thread_id=s.thread_id, turn_id=s.turn_id, epoch=s.epoch), thread_id=s.thread_id, turn_id=s.turn_id, epoch=s.epoch)
    raw_item_id = p.get("itemId")
    item_id = "" if raw_item_id is None else str(raw_item_id)
    s = replace(s, retry_errors_seen=dec.state.seen, saw_content_delta=s.saw_content_delta or (channel == "content" and bool(delta)))
    if channel == "reasoning_summary" and item_id and delta.strip() and item_id not in s.streamed_summary_items:
        s = replace(s, streamed_summary_items=(*s.streamed_summary_items, item_id))
    data: dict[str, object] = {"channel": channel, "delta": delta, "item_id": item_id, "thread_id": s.thread_id, "turn_id": s.turn_id}
    return s, (ProtocolEffect(EffectKind.EMIT_DELTA, data),)


def _correlated_summary_text(p: JsonMap) -> str:
    """Текст reasoning-сводки из `item/completed` (app-server отдаёт её только в финале item)."""
    item = _as_map(p.get("item"))
    if item is None or item.get("type") != "reasoning":
        return ""
    summary = item.get("summary")
    if not isinstance(summary, list):
        return ""
    parts = [part for part in summary if isinstance(part, str) and part.strip()]
    return "\n\n".join(parts)

def _on_activity(s: ProtocolState, method: str, p: JsonMap, *, bridge_mcp_admitted: bool = False) -> TransitionResult:
    """Живые фреймы хода без клиентской дельты продлевают окно активности (AD-001)."""
    if s.phase is not ProtocolPhase.TURN_ACTIVE or s.thread_id is None or s.turn_id is None or p.get("threadId") != s.thread_id or p.get("turnId") not in (None, s.turn_id):
        return s, ()
    if not s.zero_canon and not bridge_mcp_admitted and sg.is_forbidden_native_tool_event(method, p, suppress_tools=s.suppress_tools):
        return s, (ProtocolEffect(EffectKind.EMIT_PROGRESS, {"kind": "suppressed_native_tool_blocked", "blocked_method": method, "blocked_native_tool": True, "thread_id": s.thread_id, "turn_id": s.turn_id}),)
    effects: list[ProtocolEffect] = []
    progress: dict[str, object] = {"kind": method, "thread_id": s.thread_id, "turn_id": s.turn_id}
    if method == "item/completed":
        item_id = "" if (raw_id := (_as_map(p.get("item")) or {}).get("id") or p.get("itemId")) is None else str(raw_id)
        progress["item_id"], progress["item_completed"] = item_id, True
        if s.track_commentary and (phase := ccp.extract_agent_message_phase(method, p)) is not None:
            progress["agent_message_phase"] = phase
        if p.get("turnId") == s.turn_id and (summary := _correlated_summary_text(p)) and (not item_id or item_id not in s.streamed_summary_items):
            effects.append(ProtocolEffect(EffectKind.EMIT_DELTA, {"channel": "reasoning", "delta": summary, "item_id": item_id, "thread_id": s.thread_id, "turn_id": s.turn_id}))
        if s.turn_id is not None and p.get("turnId") == s.turn_id and not s.saw_content_delta and (msg_text := ccp.extract_completed_agent_message_text(method, p)):
            effects.append(ProtocolEffect(EffectKind.EMIT_DELTA, {"channel": "content", "delta": msg_text, "item_id": item_id, "thread_id": s.thread_id, "turn_id": s.turn_id}))
            s = replace(s, saw_content_delta=True)
    if sg.is_pass_boundary_event(method, saw_delta_in_turn=s.saw_content_delta, suppress_tools=s.suppress_tools, params=p):
        progress["pass_boundary"], progress["suppressed_turn"] = True, s.suppress_tools
        s = replace(s, saw_content_delta=False)
    return s, (*effects, ProtocolEffect(EffectKind.EMIT_PROGRESS, progress))

def _on_turn_started(s: ProtocolState, p: JsonMap) -> TransitionResult:
    tid = _extract_id(p, "turn", "turnId")
    if p.get("threadId") == s.thread_id and s.turn_id is None and tid is not None:
        policy = s.retry_policy if s.retry_policy is not None else rle.load_retry_policy_snapshot(zero_canon=s.zero_canon)
        return replace(s, turn_id=tid, retry_policy=policy), (ProtocolEffect(EffectKind.EMIT_TURN_ACK, {"thread_id": s.thread_id, "turn_id": tid}),)
    return s, ()

@codex_wire.native_notifications(_on_delta, _fail)
def _on_turn_notification(s: ProtocolState, method: str, p: JsonMap, *, bridge_mcp_admitted: bool = False) -> TransitionResult:
    if method == "turn/started":
        return _on_turn_started(s, p)
    if method == "turn/completed":
        return _on_turn_completed(s, p)
    if s.suppress_tools and not s.zero_canon and ((not bridge_mcp_admitted and sg.is_forbidden_native_tool_event(method, p, suppress_tools=s.suppress_tools)) or cmw.is_forbidden_elicitation_method(method)):
        if s.phase is not ProtocolPhase.TURN_ACTIVE or s.thread_id is None or s.turn_id is None or p.get("threadId") != s.thread_id or p.get("turnId") not in (None, s.turn_id):
            return s, ()
        return s, (ProtocolEffect(EffectKind.EMIT_PROGRESS, {"kind": "suppressed_native_tool_blocked", "blocked_method": method, "blocked_native_tool": True, "thread_id": s.thread_id, "turn_id": s.turn_id}),)
    if method in _DELTAS:
        return _on_delta(s, _DELTAS[method], p)
    if method in _ACTIVITY_METHODS:
        return _on_activity(s, method, p, bridge_mcp_admitted=bridge_mcp_admitted)
    if method == "error" and p.get("threadId") in (None, s.thread_id):
        msg = _err(p.get("error"), "upstream err")
        if is_context_overflow_text(msg):
            return _fail(s, OVERFLOW_ERROR_CODE, msg)
        if p.get("willRetry") is True and rle.ignore_retry(p.get("error")):
            policy = s.retry_policy if s.retry_policy is not None else rle.load_retry_policy_snapshot(zero_canon=s.zero_canon)
            dec = rs.on_will_retry(rs.ReconnectState(seen=s.retry_errors_seen, terminal=s.phase in _TERMINAL_PHASES, thread_id=s.thread_id, turn_id=s.turn_id, epoch=s.epoch), policy, thread_id=s.thread_id, turn_id=s.turn_id, epoch=s.epoch)
            if dec.should_fail:
                return _fail(replace(s, retry_errors_seen=dec.state.seen, retry_policy=policy), "resident_protocol_failed", f"{msg} (willRetry limit {policy.max_will_retry_count} exceeded)")
            return replace(s, retry_errors_seen=dec.state.seen, retry_policy=policy), ()
        return _fail(s, "resident_protocol_failed", msg)
    return s, ()

def _on_turn_frame(s: ProtocolState, frame: JsonMap) -> TransitionResult:
    if "id" in frame and ("result" in frame or "error" in frame):
        return _on_turn_response(s, frame)
    method = _str(frame.get("method"))
    if "id" in frame and s.suppress_tools and not s.zero_canon and cmw.is_forbidden_elicitation_method(method):
        return s, (ProtocolEffect(EffectKind.SEND_FRAME, {"jsonrpc": "2.0", "id": frame["id"], "error": {"code": -32001, "message": "elicitation disabled"}}), ProtocolEffect(EffectKind.EMIT_PROGRESS, {"kind": "suppressed_native_tool_blocked", "blocked_method": method, "blocked_native_tool": True, "thread_id": s.thread_id, "turn_id": s.turn_id}))
    return _on_turn_notification(s, method, _as_map(frame.get("params")) or {}) if method is not None else (s, ())


_FRAMES: Mapping[ProtocolPhase, _Handler] = {ProtocolPhase.INITIALIZING: _on_handshake_frame, ProtocolPhase.THREAD_STARTING: _on_handshake_frame, ProtocolPhase.TURN_ACTIVE: _on_turn_frame}
_CMDS: Mapping[EventKind, _CmdHandler] = {EventKind.START_INITIALIZE: _start_initialize, EventKind.START_THREAD: _start_thread, EventKind.START_TURN: _start_turn, EventKind.CANCEL_TURN: _cancel_turn, EventKind.ADVANCE_EPOCH: _advance_epoch}


def _on_server_frame(state: ProtocolState, event: ProtocolEvent) -> TransitionResult:
    if event.epoch is not None and event.epoch != state.epoch:
        return state, ()
    if "jsonrpc" in event.payload and event.payload["jsonrpc"] != "2.0":
        return _fail(state, "resident_protocol_failed", "invalid jsonrpc version")
    handler = _FRAMES.get(state.phase)
    return handler(state, event.payload) if handler is not None else (state, ())


def transition(state: ProtocolState, event: ProtocolEvent) -> TransitionResult:
    """Pure transition(state, event) -> (new_state, effects) with zero I/O."""
    if event.kind is EventKind.SERVER_FRAME:
        return _on_server_frame(state, event)
    if event.kind is EventKind.TRANSPORT_ERROR:
        code = _str(event.payload.get("code")) or "upstream_incomplete_stream"
        return _fail(state, code, _str(event.payload.get("message")) or "transport err")
    cmd = _CMDS.get(event.kind)
    return cmd(state, event) if cmd is not None else _fail(state, "resident_protocol_failed", f"unknown event: {event.kind!r}")
